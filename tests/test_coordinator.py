"""Tests for the adaptive, battery-safe StarPilotDataUpdateCoordinator."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.starpilot.api import (
    GalaxyEndpoint,
    StarPilotAuthError,
    StarPilotConnectionError,
)
from custom_components.starpilot.const import (
    CONF_ACTIVE_SCAN_INTERVAL,
    CONF_DEVICE_NAME,
    CONF_ENABLE_SENTRY_POLLING,
    CONF_HEAVY_SCAN_INTERVAL,
    CONF_LOW_VOLTAGE_THRESHOLD,
    CONF_OFFLINE_SCAN_INTERVAL,
    CONF_PARKED_POLL_MODE,
    CONF_PARKED_SCAN_INTERVAL,
    PARKED_MODE_HEARTBEAT_ONLY,
    PARKED_MODE_PAUSE,
    STATE_DRIVING,
    STATE_OFFLINE,
    STATE_PARKED,
)
from custom_components.starpilot.coordinator import StarPilotDataUpdateCoordinator

from .fixtures import (
    CRASH_REPORTS_RESPONSE,
    DEVICE_NAME_RESPONSE,
    DEVICE_STATE_DRIVING,
    DEVICE_STATE_PARKED,
    DRIVE_STATS_RESPONSE,
    FIRESTAR_URL,
    GALAXY_STATUS_RESPONSE,
    MAP_STATUS_RESPONSE,
    MODEL_STATUS_RESPONSE,
    NAVIGATION_STATUS_RESPONSE,
    SENTRY_EVENTS_RESPONSE,
    SENTRY_NOTIFICATIONS_RESPONSE,
    SOFTWARE_STATUS_RESPONSE,
    SYSTEM_SUMMARY_LOW_BATTERY,
    SYSTEM_SUMMARY_NORMAL,
)


class MockGalaxyClient:
    """Stubbed StarPilotGalaxyClient tracking every endpoint invocation."""

    def __init__(self) -> None:
        self.active_endpoint = GalaxyEndpoint.from_firestar(FIRESTAR_URL)
        self.calls: list[str] = []
        self.device_state: dict[str, Any] | Exception = dict(DEVICE_STATE_DRIVING)
        self.system_summary: dict[str, Any] = dict(SYSTEM_SUMMARY_NORMAL)
        self.drive_stats: dict[str, Any] = dict(DRIVE_STATS_RESPONSE)

    async def async_get_device_state(self) -> dict[str, Any]:
        self.calls.append("device_state")
        if isinstance(self.device_state, Exception):
            raise self.device_state
        return self.device_state

    async def async_get_system_summary(self) -> dict[str, Any]:
        self.calls.append("system_summary")
        return self.system_summary

    async def async_get_navigation_status(self) -> dict[str, Any]:
        self.calls.append("navigation_status")
        return dict(NAVIGATION_STATUS_RESPONSE)

    async def async_get_device_name(self) -> str:
        self.calls.append("device_name")
        return DEVICE_NAME_RESPONSE["name"]

    async def async_get_drive_stats(self, timezone: str = "UTC") -> dict[str, Any]:
        self.calls.append(f"drive_stats:{timezone}")
        return self.drive_stats

    async def async_get_software_status(self) -> dict[str, Any]:
        self.calls.append("software_status")
        return dict(SOFTWARE_STATUS_RESPONSE)

    async def async_get_model_status(self) -> dict[str, Any]:
        self.calls.append("model_status")
        return dict(MODEL_STATUS_RESPONSE)

    async def async_get_map_status(self) -> dict[str, Any]:
        self.calls.append("map_status")
        return dict(MAP_STATUS_RESPONSE)

    async def async_get_map_operation(self) -> dict[str, Any]:
        self.calls.append("map_operation")
        return {"state": "idle"}

    async def async_get_crash_reports(self) -> dict[str, Any]:
        self.calls.append("crash_reports")
        return dict(CRASH_REPORTS_RESPONSE)

    async def async_get_galaxy_status(self) -> dict[str, Any]:
        self.calls.append("galaxy_status")
        return dict(GALAXY_STATUS_RESPONSE)

    async def async_get_sentry_events(self) -> dict[str, Any]:
        self.calls.append("sentry_events")
        return dict(SENTRY_EVENTS_RESPONSE)

    async def async_get_sentry_notifications(self) -> dict[str, Any]:
        self.calls.append("sentry_notifications")
        return dict(SENTRY_NOTIFICATIONS_RESPONSE)


async def test_tiered_polling_driving_and_offline_caching() -> None:
    """Driving polls fast endpoints every tick, heavy only on interval; offline preserves cache."""
    hass = HomeAssistant(time_zone="America/New_York")
    entry = ConfigEntry(
        data={CONF_DEVICE_NAME: "My Civic"},
        options={
            CONF_ACTIVE_SCAN_INTERVAL: 25,
            CONF_HEAVY_SCAN_INTERVAL: 300,
            CONF_OFFLINE_SCAN_INTERVAL: 180,
        },
    )
    client = MockGalaxyClient()
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]

    # Tick 1 (first sync): fetches fast + heavy
    await coord.async_config_entry_first_refresh()
    assert coord.data.online is True
    assert coord.data.vehicle_state == STATE_DRIVING
    assert coord.update_interval == timedelta(seconds=25)
    assert "drive_stats:America/New_York" in client.calls
    assert coord.data.drive_stats["totals"]["drives"] == 62

    # Tick 2 (immediately after while driving): fast only, heavy skipped
    client.calls.clear()
    await coord.async_request_refresh()
    assert "device_state" in client.calls
    assert "system_summary" in client.calls
    assert "navigation_status" in client.calls
    assert not any(c.startswith("drive_stats") for c in client.calls)

    # Tick 3 (ignition turned off, device unreachable): preserves cached stats cleanly!
    client.calls.clear()
    client.device_state = StarPilotConnectionError("offline")
    await coord.async_request_refresh()
    assert coord.data.online is False
    assert coord.data.vehicle_state == STATE_OFFLINE
    assert coord.update_interval == timedelta(seconds=180)
    assert coord.data.drive_stats["totals"]["drives"] == 62  # preserved!


async def test_parked_pause_mode_protects_battery() -> None:
    """In PARKED_MODE_PAUSE, coordinator performs 1 post-drive sync then pauses heavy polling."""
    hass = HomeAssistant()
    entry = ConfigEntry(
        options={
            CONF_PARKED_POLL_MODE: PARKED_MODE_PAUSE,
            CONF_PARKED_SCAN_INTERVAL: 900,
        }
    )
    client = MockGalaxyClient()
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]

    # Start driving
    await coord.async_config_entry_first_refresh()
    assert coord.data.vehicle_state == STATE_DRIVING

    # Transition to parked -> should perform ONE post-drive sync
    client.calls.clear()
    client.device_state = dict(DEVICE_STATE_PARKED)
    await coord.async_request_refresh()
    assert coord.data.vehicle_state == STATE_PARKED
    assert coord.data.parked_polling_paused is False
    assert coord.update_interval == timedelta(seconds=900)
    assert any(c.startswith("drive_stats") for c in client.calls)

    # Subsequent parked tick -> paused (heartbeat only!)
    client.calls.clear()
    await coord.async_request_refresh()
    assert coord.data.parked_polling_paused is True
    assert client.calls == ["device_state"]

    # Manual full refresh button overrides pause once
    client.calls.clear()
    await coord.async_request_full_refresh()
    assert any(c.startswith("drive_stats") for c in client.calls)


async def test_low_voltage_backoff_throttles_parked_polling() -> None:
    """When parked 12V drops below threshold, heavy and Sentry polling are skipped."""
    hass = HomeAssistant()
    entry = ConfigEntry(
        options={
            CONF_PARKED_POLL_MODE: PARKED_MODE_HEARTBEAT_ONLY,
            CONF_LOW_VOLTAGE_THRESHOLD: 12.1,
            CONF_ENABLE_SENTRY_POLLING: True,
        }
    )
    client = MockGalaxyClient()
    client.device_state = dict(DEVICE_STATE_PARKED)
    client.system_summary = dict(SYSTEM_SUMMARY_LOW_BATTERY)  # 11.75V < 12.1V
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]
    # Clear initial force_full so automatic low-voltage throttle kicks in
    coord._force_full_next = False

    await coord.async_request_refresh()
    assert coord.data.low_voltage_backoff is True
    assert client.calls == ["device_state", "system_summary"]
    assert "sentry_events" not in client.calls


async def test_auth_error_triggers_config_entry_auth_failed() -> None:
    """StarPilotAuthError raises ConfigEntryAuthFailed for HA reauth flow."""
    hass = HomeAssistant()
    entry = ConfigEntry()
    client = MockGalaxyClient()
    client.device_state = StarPilotAuthError("Bad password")
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]

    with pytest.raises(ConfigEntryAuthFailed):
        await coord.async_config_entry_first_refresh()
