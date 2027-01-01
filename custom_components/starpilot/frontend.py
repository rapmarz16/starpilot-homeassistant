"""Built-in StarPilot Galaxy theme and auto-wired sidebar dashboard for Home Assistant."""

from __future__ import annotations

import copy
import logging
from pathlib import Path
import re
from typing import Any

from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError

from .const import (
    CONF_SHOW_SIDEBAR_DASHBOARD,
    DEFAULT_SHOW_SIDEBAR_DASHBOARD,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

THEME_NAME = "StarPilot Galaxy"
DASHBOARD_URL_PATH = "starpilot-galaxy"
DASHBOARD_TITLE = "StarPilot"
DASHBOARD_ICON = "starpilot:logo"
ICON_JS_URL_PATH = "/starpilot/starpilot-icons.js"
ICON_JS_EXTRA_URL = f"{ICON_JS_URL_PATH}?v=1"
CARD_JS_URL_PATH = "/starpilot/starpilot-card.js"
CARD_JS_EXTRA_URL = f"{CARD_JS_URL_PATH}?v=1"
LOGO_IMAGE_URL_PATH = "/starpilot/logo.png"
_FRONTEND_STATE_KEY = f"{DOMAIN}_frontend_state"
_STATIC_REGISTERED_KEY = f"{DOMAIN}_static_registered"

# StarPilot Galaxy-inspired UI tokens (matching StarPilot Galaxy palette)
STARPILOT_GALAXY_THEME: dict[str, Any] = {
    "primary-color": "#9d72ff",
    "light-primary-color": "#b38fff",
    "dark-primary-color": "#7849e8",
    "accent-color": "#4de8e8",
    "text-primary-color": "#f4f3fa",
    "text-light-primary-color": "#ede4ff",
    "ha-card-border-radius": "16px",
    "ha-card-border-width": "1px",
    "ha-dialog-border-radius": "22px",
    "ha-bar-rounding": "9999px",
    "control-border-radius": "12px",
    "input-shape-border-radius": "12px",
    "primary-font-family": (
        '"Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif'
    ),
    "paper-font-common-base_-_font-family": "var(--primary-font-family)",
    "paper-font-common-code_-_font-family": "ui-monospace, SFMono-Regular, Menlo, monospace",
    "modes": {
        "dark": {
            "primary-background-color": "#070712",
            "secondary-background-color": "#0f0c1d",
            "lovelace-background": (
                "radial-gradient(circle at 12% 8%, rgba(157, 114, 255, 0.16), transparent 42%), "
                "radial-gradient(circle at 88% 12%, rgba(77, 232, 232, 0.10), transparent 38%), "
                "linear-gradient(180deg, #070712 0%, #0d0a1c 100%)"
            ),
            "card-background-color": "rgba(22, 18, 40, 0.80)",
            "ha-card-background": "rgba(22, 18, 40, 0.80)",
            "ha-card-border-color": "rgba(255, 255, 255, 0.12)",
            "ha-card-box-shadow": "0 8px 28px rgba(0, 0, 0, 0.38)",
            "clear-background-color": "#151226",
            "app-header-background-color": "rgba(13, 10, 26, 0.88)",
            "app-header-text-color": "#f4f3fa",
            "sidebar-background-color": "#0c0a18",
            "sidebar-text-color": "#a6a3c2",
            "sidebar-icon-color": "#8c89aa",
            "sidebar-selected-text-color": "#ede4ff",
            "sidebar-selected-icon-color": "#9d72ff",
            "divider-color": "rgba(255, 255, 255, 0.08)",
            "outline-color": "rgba(255, 255, 255, 0.10)",
            "primary-text-color": "#f4f3fa",
            "secondary-text-color": "#a6a3c2",
            "disabled-text-color": "#6b688a",
            "state-icon-color": "#9d72ff",
            "state-icon-active-color": "#4de8e8",
            "state-active-color": "#5ce8d9",
            "success-color": "#5ce8d9",
            "warning-color": "#ffc878",
            "error-color": "#ff577b",
            "info-color": "#60a5fa",
            "state-binary_sensor-active-color": "#5ce8d9",
            "state-switch-active-color": "#9d72ff",
            "state-update-active-color": "#ffc878",
            "switch-checked-button-color": "#9d72ff",
            "switch-checked-track-color": "rgba(157, 114, 255, 0.42)",
            "switch-unchecked-button-color": "#8c89aa",
            "switch-unchecked-track-color": "rgba(255, 255, 255, 0.14)",
            "input-fill-color": "rgba(30, 25, 54, 0.85)",
            "input-ink-color": "#f4f3fa",
            "input-label-ink-color": "#a6a3c2",
            "mdc-theme-surface": "#151226",
            "mdc-dialog-surface-color": "#151226",
        },
        "light": {
            "primary-color": "#7849e8",
            "accent-color": "#0b9696",
            "primary-background-color": "#eef1fa",
            "secondary-background-color": "#e6e9f6",
            "lovelace-background": (
                "radial-gradient(circle at 12% 8%, rgba(120, 73, 232, 0.10), transparent 44%), "
                "radial-gradient(circle at 88% 12%, rgba(11, 150, 150, 0.08), transparent 40%), "
                "linear-gradient(180deg, #eef1fa 0%, #f5f3fc 100%)"
            ),
            "card-background-color": "rgba(255, 255, 255, 0.88)",
            "ha-card-background": "rgba(255, 255, 255, 0.88)",
            "ha-card-border-color": "rgba(120, 73, 232, 0.20)",
            "ha-card-box-shadow": "0 8px 24px rgba(80, 60, 140, 0.08)",
            "app-header-background-color": "#ffffff",
            "app-header-text-color": "#171526",
            "sidebar-background-color": "#f4f2fa",
            "sidebar-text-color": "#565275",
            "sidebar-icon-color": "#6c678c",
            "sidebar-selected-text-color": "#471fa8",
            "sidebar-selected-icon-color": "#7849e8",
            "divider-color": "rgba(120, 73, 232, 0.12)",
            "primary-text-color": "#171526",
            "secondary-text-color": "#565275",
            "disabled-text-color": "#8c89aa",
            "state-icon-color": "#7849e8",
            "state-icon-active-color": "#0b9696",
            "state-active-color": "#07756c",
            "success-color": "#07756c",
            "warning-color": "#9e5d00",
            "error-color": "#d63a62",
            "info-color": "#2563eb",
        },
    },
}


def _slugify(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "vehicle"


def _escape_markdown_jinja(text: str) -> str:
    """Escape untrusted remote device names before inserting into a HA Markdown Jinja2 card."""
    cleaned = re.sub(r"[\r\n\t\x00-\x1f\x7f]+", " ", text).strip()
    cleaned = cleaned.replace("<", "").replace(">", "")
    # Prevent breaking out of {% raw %}...{% endraw %}
    cleaned = re.sub(r"\{%-?\s*endraw\s*-?%\}", "", cleaned, flags=re.IGNORECASE)
    cleaned = cleaned[:100].strip() or DASHBOARD_TITLE
    return "{% raw %}" + cleaned + "{% endraw %}"


def _get_themes_dict(hass: HomeAssistant) -> dict[str, Any] | None:
    """Locate HA frontend's DATA_THEMES dict safely across HA versions."""
    key: Any = "frontend_themes"
    try:
        from homeassistant.components.frontend.helpers import DATA_THEMES

        key = DATA_THEMES
    except ImportError:
        try:
            from homeassistant.components.frontend import DATA_THEMES

            key = DATA_THEMES
        except ImportError:
            pass

    themes = hass.data.get(key)
    if isinstance(themes, dict):
        return themes
    fallback = hass.data.get("frontend_themes")
    return fallback if isinstance(fallback, dict) else None


def _get_lovelace_dashboards(hass: HomeAssistant) -> dict[str | None, Any] | None:
    """Locate HA Lovelace's dashboards dict across HA 2025.12 and 2026.x."""
    lovelace_key: Any = "lovelace"
    try:
        from homeassistant.components.lovelace.const import LOVELACE_DATA

        lovelace_key = LOVELACE_DATA
    except ImportError:
        pass

    lovelace_data = hass.data.get(lovelace_key)
    if lovelace_data is None:
        lovelace_data = hass.data.get("lovelace")
    if lovelace_data is None:
        return None

    dashboards = getattr(lovelace_data, "dashboards", None)
    if isinstance(dashboards, dict):
        return dashboards
    if isinstance(lovelace_data, dict) and isinstance(
        lovelace_data.get("dashboards"), dict
    ):
        return lovelace_data["dashboards"]
    return None


def _resolve_car_device_id(hass: HomeAssistant, coordinator: Any) -> str | None:
    """Resolve the Home Assistant device_id for a StarPilot config entry."""
    entry = coordinator.entry
    identifier = entry.unique_id or entry.entry_id
    try:
        from homeassistant.helpers import device_registry as dr

        dev_reg = dr.async_get(hass)
        if hasattr(dr, "async_entries_for_config_entry"):
            devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
            for dev in devices:
                if (DOMAIN, identifier) in dev.identifiers:
                    return dev.id
            if devices:
                return devices[0].id
        elif hasattr(dev_reg, "async_get_device_by_identifier"):
            dev = dev_reg.async_get_device_by_identifier((DOMAIN, identifier))
            if dev is not None:
                return dev.id
        elif hasattr(dev_reg, "async_get_device"):
            dev = dev_reg.async_get_device(identifiers={(DOMAIN, identifier)})
            if dev is not None:
                return dev.id
    except Exception as err:  # pragma: no cover - defensive
        _LOGGER.debug("Unable to resolve StarPilot device_id: %s", err)
    return None


def _resolve_car_entities(
    hass: HomeAssistant, coordinator: Any
) -> dict[str, str]:
    """Resolve real HA entity IDs for one StarPilot config entry via entity registry."""
    entry = coordinator.entry
    entry_key = entry.unique_id or entry.entry_id
    prefix = f"{entry_key}_"

    resolved: dict[str, str] = {}
    try:
        from homeassistant.helpers import entity_registry as er

        ent_reg = er.async_get(hass)
        for ent in er.async_entries_for_config_entry(ent_reg, entry.entry_id):
            if ent.disabled_by is not None:
                continue
            uid = getattr(ent, "unique_id", "") or ""
            if uid.startswith(prefix):
                suffix = uid[len(prefix) :]
                resolved[suffix] = ent.entity_id
    except Exception as err:  # pragma: no cover - defensive
        _LOGGER.debug("Unable to read entity registry for StarPilot dashboard: %s", err)

    return resolved


def _tile(
    entity_id: str | None,
    name: str,
    color: str,
    columns: int = 6,
    *,
    tap_toggle: bool = False,
) -> dict[str, Any] | None:
    if not entity_id:
        return None
    card: dict[str, Any] = {
        "type": "tile",
        "entity": entity_id,
        "name": name,
        "color": color,
        "grid_options": {"columns": columns, "rows": 1},
    }
    if tap_toggle:
        card["tap_action"] = {"action": "toggle"}
    return card


def _gauge(
    entity_id: str | None,
    name: str,
    *,
    min_val: float,
    max_val: float,
    segments: list[dict[str, Any]],
    columns: int = 6,
    rows: int = 3,
) -> dict[str, Any] | None:
    if not entity_id:
        return None
    return {
        "type": "gauge",
        "entity": entity_id,
        "name": name,
        "min": min_val,
        "max": max_val,
        "needle": True,
        "segments": segments,
        "grid_options": {"columns": columns, "rows": rows},
    }


def _section(
    heading: str,
    icon: str,
    body_cards: list[dict[str, Any] | None],
    *,
    column_span: int = 1,
) -> dict[str, Any] | None:
    """Build a grid section with a title heading only when it contains at least one card."""
    items = _compact(body_cards)
    if not items:
        return None
    section: dict[str, Any] = {
        "type": "grid",
        "cards": [
            {
                "type": "heading",
                "heading": heading,
                "heading_style": "title",
                "icon": icon,
            },
            *items,
        ],
    }
    if column_span != 1:
        section["column_span"] = column_span
    return section


def _compact(items: list[dict[str, Any] | None]) -> list[dict[str, Any]]:
    return [item for item in items if item is not None]


def _conditional_not_unknown(
    entity_id: str | None, card: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Wrap a card in a HA conditional card so it hides when an entity is unknown/unavailable."""
    if not entity_id or card is None:
        return None
    inner = dict(card)
    grid_options = inner.pop("grid_options", None)
    wrapper: dict[str, Any] = {
        "type": "conditional",
        "conditions": [
            {"condition": "state", "entity": entity_id, "state_not": "unknown"},
            {"condition": "state", "entity": entity_id, "state_not": "unavailable"},
        ],
        "card": inner,
    }
    if grid_options is not None:
        wrapper["grid_options"] = grid_options
    return wrapper


def _conditional_state_on(
    entity_id: str | None, card: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Wrap a card in a HA conditional card visible only when entity state is 'on'."""
    if not entity_id or card is None:
        return None
    inner = dict(card)
    grid_options = inner.pop("grid_options", None)
    wrapper: dict[str, Any] = {
        "type": "conditional",
        "conditions": [
            {"condition": "state", "entity": entity_id, "state": "on"},
        ],
        "card": inner,
    }
    if grid_options is not None:
        wrapper["grid_options"] = grid_options
    return wrapper


def build_car_view(
    hass: HomeAssistant,
    coordinator: Any,
    *,
    path: str,
) -> dict[str, Any]:
    """Build a modern StarPilot Galaxy Sections view wired to a car's real entity IDs."""
    e = _resolve_car_entities(hass, coordinator)
    car_name = (
        (coordinator.data.device_name if getattr(coordinator, "data", None) else None)
        or coordinator.entry.title
        or DASHBOARD_TITLE
    )

    badges = _compact(
        [
            {"type": "entity", "entity": eid, "name": label, "color": color}
            if (eid := e.get(key))
            else None
            for key, label, color in (
                ("binary_online", "Link", "#5ce8d9"),
                ("sensor_vehicle_state", "State", "#9d72ff"),
                ("sensor_battery_voltage", "Battery", "#4de8e8"),
                ("sensor_active_model", "Model", "#9d72ff"),
                ("binary_update_available", "Update", "#ffc878"),
            )
        ]
    )

    # Full-width top StarPilot Galaxy command banner (keeps all 3 columns aligned underneath)
    hero_parts: list[str] = []
    if state_id := e.get("sensor_vehicle_state"):
        hero_parts.append(f"**Status:** {{{{ states('{state_id}') | title }}}}")
    if online_id := e.get("binary_online"):
        conn_id = e.get("sensor_active_connection")
        conn_tpl = (
            f" ({{{{ states('{conn_id}') | replace('_', ' ') | title }}}})"
            if conn_id
            else ""
        )
        hero_parts.append(
            f"**Link:** {{{{ 'Online' if is_state('{online_id}', 'on') else 'Offline' }}}}{conn_tpl}"
        )
    if branch_id := e.get("sensor_software_branch"):
        hero_parts.append(f"**Branch:** `{{{{ states('{branch_id}') }}}}`")
    if updater_id := e.get("sensor_updater_status"):
        hero_parts.append(
            f"**Updater:** {{{{ states('{updater_id}') | replace('_', ' ') | title }}}}"
        )
    if model_id := e.get("sensor_active_model"):
        hero_parts.append(f"**Model:** {{{{ states('{model_id}') }}}}")

    safe_car_name = _escape_markdown_jinja(car_name)
    hero_content = (
        f'## <img src="{LOGO_IMAGE_URL_PATH}" alt="StarPilot" width="28" height="28" '
        f'style="vertical-align: -6px; margin-right: 6px;"> {safe_car_name}'
    )
    if hero_parts:
        hero_content += "\n" + " · ".join(hero_parts)

    hero_section: dict[str, Any] = {
        "type": "grid",
        "column_span": 3,
        "cards": [
            {
                "type": "markdown",
                "grid_options": {"columns": "full"},
                "content": hero_content,
            }
        ],
    }

    # Row 1 (Left): All-Time Totals — twin arc gauges + 3 full-width total tiles
    sec_all_time = _section(
        "All-Time Totals",
        "mdi:trophy-outline",
        [
            _gauge(
                e.get("sensor_total_engaged_percent"),
                "Engagement",
                min_val=0,
                max_val=100,
                segments=[
                    {"from": 0, "color": "#ff577b"},
                    {"from": 40, "color": "#ffc878"},
                    {"from": 70, "color": "#9d72ff"},
                    {"from": 85, "color": "#5ce8d9"},
                ],
            ),
            _gauge(
                e.get("sensor_total_aol_percent"),
                "Always-On Lateral",
                min_val=0,
                max_val=100,
                segments=[
                    {"from": 0, "color": "#ff577b"},
                    {"from": 40, "color": "#ffc878"},
                    {"from": 70, "color": "#9d72ff"},
                    {"from": 85, "color": "#4de8e8"},
                ],
            ),
            _tile(e.get("sensor_total_distance"), "Total Distance", "#4de8e8", 12),
            _tile(e.get("sensor_total_duration"), "Total Drive Time", "#4de8e8", 12),
            _tile(e.get("sensor_total_drives"), "Total Drives", "#9d72ff", 12),
        ],
    )

    # Row 1 (Center): Vehicle & Navigation — live status, quick controls & compact 3-row map
    dest_id = e.get("sensor_navigation_destination")
    nav_home_data: dict[str, Any] = {"zone": "zone.home"}
    if device_id := _resolve_car_device_id(hass, coordinator):
        nav_home_data["device_id"] = device_id
    sec_vehicle = _section(
        "Vehicle & Navigation",
        "mdi:car-connected",
        [
            _tile(e.get("binary_online"), "Connection", "#5ce8d9"),
            _tile(e.get("sensor_vehicle_state"), "Vehicle State", "#9d72ff"),
            _tile(e.get("sensor_active_model"), "Driving Model", "#9d72ff"),
            _tile(e.get("sensor_navigation_status"), "Navigation", "#4de8e8"),
            _conditional_not_unknown(
                dest_id,
                _tile(dest_id, "Destination", "#4de8e8", 12),
            ),
            {
                "type": "entities",
                "show_header_toggle": False,
                "grid_options": {"columns": 12},
                "entities": [
                    {
                        "entity": e["text_send_destination"],
                        "name": "Navigate To (Address / Place)",
                    }
                ],
            }
            if "text_send_destination" in e
            else None,
            _tile(
                e.get("button_refresh"),
                "Refresh Now",
                "#9d72ff",
                6,
                tap_toggle=True,
            ),
            {
                "type": "tile",
                "entity": "zone.home",
                "name": "Navigate Home",
                "icon": "mdi:home-map-marker",
                "color": "#4de8e8",
                "vertical": False,
                "hide_state": True,
                "grid_options": {"columns": 6, "rows": 1},
                "tap_action": {
                    "action": "perform-action",
                    "perform_action": f"{DOMAIN}.send_destination",
                    "data": nav_home_data,
                },
                "icon_tap_action": {
                    "action": "perform-action",
                    "perform_action": f"{DOMAIN}.send_destination",
                    "data": nav_home_data,
                },
            },
            _conditional_not_unknown(
                dest_id,
                _tile(
                    e.get("button_clear_destination"),
                    "Clear Destination",
                    "#ff577b",
                    12,
                    tap_toggle=True,
                ),
            ),
            {
                "type": "map",
                "default_zoom": 14,
                "dark_mode": True,
                "grid_options": {"columns": 12, "rows": 3},
                "entities": [{"entity": e["location"]}],
            }
            if "location" in e
            else None,
        ],
    )

    # Row 1 (Right): Hardware Health & 12V Battery — twin arc gauges + 4 tile rows
    sec_hardware = _section(
        "Hardware & 12V Battery",
        "mdi:chip",
        [
            _gauge(
                e.get("sensor_battery_voltage"),
                "Battery Voltage",
                min_val=11,
                max_val=15,
                segments=[
                    {"from": 11, "color": "#ff577b"},
                    {"from": 12.0, "color": "#ffc878"},
                    {"from": 12.3, "color": "#5ce8d9"},
                    {"from": 14.8, "color": "#ffc878"},
                ],
            ),
            _gauge(
                e.get("sensor_storage_used_percent"),
                "Storage Used",
                min_val=0,
                max_val=100,
                segments=[
                    {"from": 0, "color": "#5ce8d9"},
                    {"from": 70, "color": "#ffc878"},
                    {"from": 85, "color": "#ff577b"},
                ],
            ),
            _tile(e.get("sensor_cpu_temp"), "CPU Temp", "#9d72ff"),
            _tile(e.get("sensor_gpu_temp"), "GPU Temp", "#4de8e8"),
            _tile(e.get("sensor_cpu_percent"), "CPU Usage", "#9d72ff"),
            _tile(e.get("sensor_memory_percent"), "Memory", "#4de8e8"),
            _tile(e.get("binary_low_voltage_backoff"), "12V Protection", "#ffc878"),
            _tile(e.get("binary_parked_polling_paused"), "Parked Paused", "#9d72ff"),
            _tile(e.get("sensor_crash_report_count"), "Crash Reports", "#ff577b"),
            _tile(e.get("sensor_active_connection"), "Active Route", "#5ce8d9"),
        ],
    )

    # Row 2 (Left): This Week — 3 tile rows
    sec_this_week = _section(
        "This Week",
        "mdi:calendar-week",
        [
            _tile(e.get("sensor_week_distance"), "Distance", "#4de8e8"),
            _tile(e.get("sensor_week_duration"), "Drive Time", "#4de8e8"),
            _tile(e.get("sensor_week_engaged_percent"), "Engaged", "#5ce8d9"),
            _tile(e.get("sensor_week_aol_percent"), "AOL", "#5ce8d9"),
            _tile(e.get("sensor_week_drives"), "Drives", "#9d72ff", 12),
        ],
    )

    # Row 2 (Center): Last Drive Insights — compact tile breakdown
    sec_last_drive = _section(
        "Last Drive Insights",
        "mdi:steering",
        [
            _tile(e.get("sensor_last_drive_distance"), "Distance", "#9d72ff"),
            _tile(e.get("sensor_last_drive_duration"), "Duration", "#4de8e8"),
            _tile(e.get("sensor_last_drive_engaged_percent"), "Engaged", "#5ce8d9"),
            _tile(e.get("sensor_last_drive_aol_percent"), "AOL", "#5ce8d9"),
            _tile(e.get("sensor_last_drive_distracted"), "Distracted", "#ffc878"),
            _tile(e.get("sensor_last_drive_unresponsive"), "Unresponsive", "#ff577b"),
            _tile(e.get("sensor_last_drive_model"), "Last Drive Model", "#9d72ff", 12),
        ],
    )

    # Row 2 (Right): Software & Updates — 4 rows total (uniform 6+6 tile pairs)
    sec_software = _section(
        "Software & Updates",
        "mdi:rocket-launch-outline",
        [
            _tile(e.get("update_software"), "StarPilot Software", "#9d72ff"),
            _tile(e.get("update_agnos"), "AGNOS OS", "#5ce8d9"),
            _tile(e.get("sensor_updater_status"), "Updater Status", "#4de8e8"),
            _tile(e.get("sensor_software_branch"), "Branch", "#9d72ff"),
            _tile(
                e.get("button_check_updates"),
                "Check Updates",
                "#4de8e8",
                tap_toggle=True,
            ),
            _tile(
                e.get("button_check_and_update"),
                "Check & Update",
                "#9d72ff",
                tap_toggle=True,
            ),
        ],
    )

    # Row 3 (Left + Center, span 2): 24h Battery Voltage trend — 4 rows total
    sec_battery_history = _section(
        "24h Battery Voltage",
        "mdi:chart-line",
        [
            {
                "type": "history-graph",
                "hours_to_show": 24,
                "grid_options": {"columns": "full", "rows": 3},
                "entities": [
                    {"entity": e["sensor_battery_voltage"], "name": "Battery (V)"}
                ],
            }
            if "sensor_battery_voltage" in e
            else None,
        ],
        column_span=2,
    )

    # Row 3 (Right): Sentry Mode & Cached Parked Snapshot — 4 rows total
    # (never uses camera_view: auto; hides empty photo cards until a Sentry event or
    # explicit parked snapshot exists)
    latest_sentry_id = e.get("sensor_latest_sentry_event")
    capture_btn_id = e.get("button_capture_wide_snapshot")
    snapshot_ready_id = e.get("binary_parked_snapshot_available")
    sec_sentry = _section(
        "Sentry Mode & Parked Camera",
        "mdi:shield-car",
        [
            _tile(e.get("sensor_sentry_event_count"), "Sentry Events", "#9d72ff"),
            _tile(latest_sentry_id, "Latest Event", "#ffc878"),
            _tile(e.get("switch_sentry_motion_alerts"), "Motion Alerts", "#9d72ff"),
            _tile(e.get("switch_sentry_battery_alerts"), "Battery Alerts", "#4de8e8"),
            _tile(
                capture_btn_id,
                "Capture Wide Snapshot (Parked Only)",
                "#9d72ff",
                12,
                tap_toggle=True,
            ),
            _conditional_not_unknown(
                latest_sentry_id,
                {
                    "type": "picture-entity",
                    "name": "Latest Sentry Photo",
                    "entity": e["latest_sentry_photo"],
                    "show_name": True,
                    "show_state": False,
                    "grid_options": {"columns": 12},
                }
                if "latest_sentry_photo" in e
                else None,
            ),
            _conditional_state_on(
                snapshot_ready_id,
                {
                    "type": "picture-entity",
                    "name": "Cached Parked Wide Snapshot",
                    "entity": e["camera_wide_snapshot"],
                    "show_name": True,
                    "show_state": False,
                    "grid_options": {"columns": 12},
                }
                if "camera_wide_snapshot" in e
                else None,
            ),
        ],
    )

    sections = _compact(
        [
            hero_section,
            sec_all_time,
            sec_vehicle,
            sec_hardware,
            sec_this_week,
            sec_last_drive,
            sec_software,
            sec_battery_history,
            sec_sentry,
        ]
    )

    return {
        "title": car_name,
        "path": path,
        "icon": DASHBOARD_ICON,
        "type": "sections",
        "max_columns": 3,
        "dense_section_placement": False,
        "theme": THEME_NAME,
        "badges": badges,
        "sections": sections,
    }


def build_dashboard_config(hass: HomeAssistant) -> dict[str, Any]:
    """Generate the full multi-car StarPilot Lovelace dashboard config dynamically."""
    coordinators: dict[str, Any] = hass.data.get(DOMAIN, {})
    views: list[dict[str, Any]] = []
    used_paths: set[str] = set()

    for entry_id, coordinator in coordinators.items():
        if not bool(
            coordinator.entry.options.get(
                CONF_SHOW_SIDEBAR_DASHBOARD, DEFAULT_SHOW_SIDEBAR_DASHBOARD
            )
        ):
            continue
        raw_name = (
            (
                coordinator.data.device_name
                if getattr(coordinator, "data", None)
                else None
            )
            or coordinator.entry.title
            or entry_id
        )
        base_path = _slugify(raw_name)
        path = base_path
        idx = 2
        while path in used_paths:
            path = f"{base_path}-{idx}"
            idx += 1
        used_paths.add(path)
        views.append(build_car_view(hass, coordinator, path=path))

    return {
        "title": DASHBOARD_TITLE,
        "views": views,
    }


DASHBOARD_ITEM_CONFIG: dict[str, Any] = {
    "id": DASHBOARD_URL_PATH,
    "url_path": DASHBOARD_URL_PATH,
    "mode": "storage",
    "title": DASHBOARD_TITLE,
    "icon": DASHBOARD_ICON,
    "show_in_sidebar": True,
    "require_admin": False,
}


class _FallbackStorageDashboard:
    """In-memory Storage Dashboard fallback when HA's lovelace module is not installed (tests)."""

    def __init__(self, hass: HomeAssistant, config: dict[str, Any]) -> None:
        self.hass = hass
        self.config: dict[str, Any] = dict(config)
        self._store: dict[str, Any] = hass.data.setdefault(
            f"{DOMAIN}_fallback_dashboard_store", {}
        )

    @property
    def url_path(self) -> str:
        return DASHBOARD_URL_PATH

    @property
    def mode(self) -> str:
        return "storage"

    async def async_get_info(self) -> dict[str, Any]:
        cfg = self._store.get("config")
        if cfg is None:
            return {"mode": "auto-gen"}
        return {"mode": self.mode, "views": len(cfg.get("views", []))}

    async def async_load(self, force: bool) -> dict[str, Any]:  # noqa: ARG002
        cfg = self._store.get("config")
        if cfg is None:
            raise _ConfigNotFound
        return cfg

    async def async_json(self, force: bool) -> Any:
        return await self.async_load(force)

    async def async_save(self, config: dict[str, Any]) -> None:
        self._store["config"] = copy.deepcopy(config)
        _fire_lovelace_updated(self.hass)

    async def async_delete(self) -> None:
        self._store.pop("config", None)
        _fire_lovelace_updated(self.hass)


class _ConfigNotFound(Exception):
    """Fallback exception matching homeassistant.components.lovelace.const.ConfigNotFound."""


def _create_storage_dashboard(hass: HomeAssistant) -> tuple[Any, tuple[type[Exception], ...]]:
    """Instantiate HA's native LovelaceStorage dashboard (editable & persisted in .storage)."""
    try:
        from homeassistant.components.lovelace.const import ConfigNotFound
        from homeassistant.components.lovelace.dashboard import LovelaceStorage

        return LovelaceStorage(hass, dict(DASHBOARD_ITEM_CONFIG)), (
            ConfigNotFound,
            _ConfigNotFound,
        )
    except ImportError:
        return _FallbackStorageDashboard(hass, DASHBOARD_ITEM_CONFIG), (_ConfigNotFound,)


def _fire_themes_updated(hass: HomeAssistant) -> None:
    bus = getattr(hass, "bus", None)
    if bus is None or not hasattr(bus, "async_fire"):
        return
    try:
        from homeassistant.const import EVENT_THEMES_UPDATED

        event_name = EVENT_THEMES_UPDATED
    except ImportError:
        event_name = "themes_updated"
    bus.async_fire(event_name)


def _fire_lovelace_updated(hass: HomeAssistant) -> None:
    bus = getattr(hass, "bus", None)
    if bus is None or not hasattr(bus, "async_fire"):
        return
    try:
        from homeassistant.const import EVENT_LOVELACE_UPDATED

        event_name = EVENT_LOVELACE_UPDATED
    except ImportError:
        event_name = "lovelace_updated"
    bus.async_fire(event_name, {"url_path": DASHBOARD_URL_PATH})


def async_register_theme(hass: HomeAssistant) -> bool:
    """Register the built-in StarPilot Galaxy theme into HA's frontend without YAML edits."""
    state: dict[str, Any] = hass.data.setdefault(_FRONTEND_STATE_KEY, {})

    def _ensure_theme_present() -> bool:
        themes = _get_themes_dict(hass)
        if themes is None:
            return False
        if THEME_NAME not in themes:
            themes[THEME_NAME] = copy.deepcopy(STARPILOT_GALAXY_THEME)
            state["owns_theme"] = True
            return True
        # If the user later supplied their own YAML theme with the same name, relinquish ownership.
        if themes[THEME_NAME] != STARPILOT_GALAXY_THEME:
            state["owns_theme"] = False
        return False

    inserted = _ensure_theme_present()
    if inserted:
        _fire_themes_updated(hass)

    # Re-inject after frontend.reload_themes if the user hasn't supplied their own YAML override
    bus = getattr(hass, "bus", None)
    if bus is not None and hasattr(bus, "async_listen") and "theme_unsub" not in state:
        try:
            from homeassistant.const import EVENT_THEMES_UPDATED

            event_name = EVENT_THEMES_UPDATED
        except ImportError:
            event_name = "themes_updated"

        @callback
        def _on_themes_updated(_event: Event) -> None:
            if _ensure_theme_present():
                _fire_themes_updated(hass)

        state["theme_unsub"] = bus.async_listen(event_name, _on_themes_updated)

    return inserted or bool(state.get("owns_theme"))


def async_unregister_theme(hass: HomeAssistant) -> None:
    """Clean up theme listener and remove the built-in theme if owned by StarPilot."""
    state: dict[str, Any] | None = hass.data.get(_FRONTEND_STATE_KEY)
    if not state:
        return

    unsub = state.pop("theme_unsub", None)
    if callable(unsub):
        unsub()

    if state.pop("owns_theme", False):
        themes = _get_themes_dict(hass)
        if themes is not None and THEME_NAME in themes:
            themes.pop(THEME_NAME, None)
            _fire_themes_updated(hass)


async def async_register_icons(hass: HomeAssistant) -> None:
    """Serve and register custom SVG icons, drop-in summary card JS, and color brand logo."""
    base_dir = Path(__file__).parent
    js_file = base_dir / "static" / "starpilot-icons.js"
    card_file = base_dir / "static" / "starpilot-card.js"
    logo_file = base_dir / "brand" / "icon.png"

    def _check_assets() -> tuple[bool, bool, bool]:
        return js_file.is_file(), card_file.is_file(), logo_file.is_file()

    exec_job = getattr(hass, "async_add_executor_job", None)
    if callable(exec_job):
        has_js, has_card, has_logo = await exec_job(_check_assets)
    else:
        has_js, has_card, has_logo = _check_assets()
    if not has_js and not has_card and not has_logo:
        return

    http = getattr(hass, "http", None)
    if http is not None and not hass.data.get(_STATIC_REGISTERED_KEY):
        if hasattr(http, "async_register_static_paths"):
            from homeassistant.components.http import StaticPathConfig

            configs: list[Any] = []
            if has_js:
                configs.append(
                    StaticPathConfig(ICON_JS_URL_PATH, str(js_file), cache_headers=True)
                )
            if has_card:
                configs.append(
                    StaticPathConfig(CARD_JS_URL_PATH, str(card_file), cache_headers=True)
                )
            if has_logo:
                configs.append(
                    StaticPathConfig(LOGO_IMAGE_URL_PATH, str(logo_file), cache_headers=True)
                )
            if configs:
                await http.async_register_static_paths(configs)
                hass.data[_STATIC_REGISTERED_KEY] = True
        elif hasattr(http, "register_static_path"):
            if has_js:
                http.register_static_path(ICON_JS_URL_PATH, str(js_file), cache_headers=True)
            if has_card:
                http.register_static_path(CARD_JS_URL_PATH, str(card_file), cache_headers=True)
            if has_logo:
                http.register_static_path(LOGO_IMAGE_URL_PATH, str(logo_file), cache_headers=True)
            hass.data[_STATIC_REGISTERED_KEY] = True

    if not has_js and not has_card:
        return

    try:
        from homeassistant.components import frontend

        if hasattr(frontend, "add_extra_js_url"):
            state: dict[str, Any] = hass.data.setdefault(_FRONTEND_STATE_KEY, {})
            if has_js:
                frontend.add_extra_js_url(hass, ICON_JS_EXTRA_URL)
                state["icon_js_registered"] = True
            if has_card:
                frontend.add_extra_js_url(hass, CARD_JS_EXTRA_URL)
                state["card_js_registered"] = True
    except Exception as err:  # pragma: no cover - defensive
        _LOGGER.debug("Skipping StarPilot custom JS registration: %s", err)


def _async_unregister_icons(hass: HomeAssistant) -> None:
    """Unregister extra JS URLs when the last StarPilot entry is unloaded."""
    state: dict[str, Any] | None = hass.data.get(_FRONTEND_STATE_KEY)
    if not state:
        return
    remove_icon = state.pop("icon_js_registered", False)
    remove_card = state.pop("card_js_registered", False)
    if remove_icon or remove_card:
        try:
            from homeassistant.components import frontend

            if hasattr(frontend, "remove_extra_js_url"):
                if remove_icon:
                    frontend.remove_extra_js_url(hass, ICON_JS_EXTRA_URL)
                if remove_card:
                    frontend.remove_extra_js_url(hass, CARD_JS_EXTRA_URL)
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.debug("Unable to unregister StarPilot custom JS: %s", err)


async def async_sync_frontend(hass: HomeAssistant) -> None:
    """Register or remove the built-in StarPilot icons, theme, and editable Storage Dashboard."""
    coordinators: dict[str, Any] = hass.data.get(DOMAIN, {})
    if not coordinators:
        _async_remove_dashboard(hass)
        async_unregister_theme(hass)
        _async_unregister_icons(hass)
        hass.data.pop(_FRONTEND_STATE_KEY, None)
        return

    try:
        await async_register_icons(hass)
    except Exception as err:  # pragma: no cover - defensive
        _LOGGER.debug("Skipping built-in StarPilot icon registration: %s", err)

    try:
        async_register_theme(hass)
    except Exception as err:  # pragma: no cover - defensive
        _LOGGER.debug("Skipping built-in StarPilot theme registration: %s", err)

    wants_dashboard = any(
        bool(
            coord.entry.options.get(
                CONF_SHOW_SIDEBAR_DASHBOARD, DEFAULT_SHOW_SIDEBAR_DASHBOARD
            )
        )
        for coord in coordinators.values()
    )

    if wants_dashboard:
        try:
            await _async_register_dashboard(hass, force_rebuild=False)
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.debug("Skipping built-in StarPilot dashboard registration: %s", err)
    else:
        _async_remove_dashboard(hass)


def _has_pending_enabled_entries(hass: HomeAssistant) -> bool:
    """Return True if other enabled StarPilot config entries have not finished loading yet."""
    coordinators: dict[str, Any] = hass.data.get(DOMAIN, {})
    config_entries = getattr(hass, "config_entries", None)
    entries_fn = getattr(config_entries, "async_entries", None)
    if not callable(entries_fn):
        return False
    enabled_ids = {
        e.entry_id
        for e in entries_fn(DOMAIN)
        if getattr(e, "disabled_by", None) is None
    }
    return bool(enabled_ids - set(coordinators.keys()))


async def async_rebuild_dashboard(hass: HomeAssistant) -> None:
    """Explicitly regenerate the editable StarPilot Storage Dashboard from configured cars."""
    cfg = build_dashboard_config(hass)
    if not cfg.get("views"):
        raise HomeAssistantError(
            "No StarPilot devices have the sidebar dashboard enabled; enable it in Configure first"
        )
    await _async_register_dashboard(hass, force_rebuild=True)


async def _async_register_dashboard(
    hass: HomeAssistant, *, force_rebuild: bool
) -> None:
    dashboards = _get_lovelace_dashboards(hass)
    if dashboards is None:
        return

    try:
        from homeassistant.components import frontend
    except ImportError:
        return

    state: dict[str, Any] = hass.data.setdefault(_FRONTEND_STATE_KEY, {})
    existing = dashboards.get(DASHBOARD_URL_PATH)

    # Do not hijack or overwrite a user's unrelated pre-existing dashboard at starpilot-galaxy.
    if existing is not None and not state.get("owns_dashboard"):
        if getattr(existing, "mode", None) != "storage":
            _LOGGER.warning(
                "Skipping StarPilot sidebar dashboard: '%s' is already registered by another dashboard",
                DASHBOARD_URL_PATH,
            )
            return
        existing_cfg = getattr(existing, "config", None)
        if (
            isinstance(existing_cfg, dict)
            and existing_cfg.get("title") not in (None, DASHBOARD_TITLE)
            and not force_rebuild
        ):
            _LOGGER.warning(
                "Skipping StarPilot sidebar dashboard: '%s' is already owned by '%s'",
                DASHBOARD_URL_PATH,
                existing_cfg.get("title"),
            )
            return

    if existing is not None and getattr(existing, "mode", None) == "storage":
        storage_dash = existing
        _, not_found_errors = _create_storage_dashboard(hass)
    else:
        storage_dash, not_found_errors = _create_storage_dashboard(hass)

    # Seed ONLY on first creation (ConfigNotFound) or explicit rebuild — never overwrite user edits!
    needs_seed = force_rebuild
    if not needs_seed:
        try:
            await storage_dash.async_load(False)
        except not_found_errors:
            needs_seed = True

    if needs_seed and not force_rebuild and _has_pending_enabled_entries(hass):
        # Defer first-time seeding until all enabled StarPilot car entries finish loading
        # so multi-car setups get all car tabs on initial seed!
        bus = getattr(hass, "bus", None)
        if bus is not None and hasattr(bus, "async_listen_once") and not state.get("deferred_seed"):
            try:
                from homeassistant.const import EVENT_HOMEASSISTANT_STARTED

                started_ev = EVENT_HOMEASSISTANT_STARTED
            except ImportError:
                started_ev = "homeassistant_started"

            async def _on_started(_event: Event) -> None:
                state.pop("deferred_seed", None)
                await async_sync_frontend(hass)

            state["deferred_seed"] = bus.async_listen_once(started_ev, _on_started)
        return

    if needs_seed:
        cfg = build_dashboard_config(hass)
        if not cfg.get("views"):
            return
        await storage_dash.async_save(cfg)

    dashboards[DASHBOARD_URL_PATH] = storage_dash
    frontend.async_register_built_in_panel(
        hass,
        "lovelace",
        sidebar_title=DASHBOARD_TITLE,
        sidebar_icon=DASHBOARD_ICON,
        frontend_url_path=DASHBOARD_URL_PATH,
        config={"mode": "storage"},
        require_admin=False,
        update=True,
    )
    state["owns_dashboard"] = True
    state["panel_registered"] = True


def _async_remove_dashboard(hass: HomeAssistant) -> None:
    """Remove the sidebar panel without deleting the user's saved dashboard customizations."""
    state: dict[str, Any] | None = hass.data.get(_FRONTEND_STATE_KEY)
    unsub_seed = state.pop("deferred_seed", None) if state else None
    if callable(unsub_seed):
        unsub_seed()

    owns_dash = bool(state.pop("owns_dashboard", False)) if state else False
    dashboards = _get_lovelace_dashboards(hass)
    if dashboards is not None and owns_dash:
        dashboards.pop(DASHBOARD_URL_PATH, None)

    if state and state.pop("panel_registered", False):
        try:
            from homeassistant.components import frontend

            frontend.async_remove_panel(hass, DASHBOARD_URL_PATH)
        except Exception as err:  # pragma: no cover - defensive
            _LOGGER.debug("Unable to remove StarPilot sidebar panel: %s", err)
