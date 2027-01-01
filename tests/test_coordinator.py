"""Tests for the adaptive, battery-safe StarPilotDataUpdateCoordinator."""

from __future__ import annotations

from datetime import timedelta
import time
from typing import Any

import pytest

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed

from custom_components.starpilot.api import (
    GalaxyEndpoint,
    StarPilotAuthError,
    StarPilotConnectionError,
    StarPilotError,
    StarPilotRateLimitError,
)
from custom_components.starpilot.const import (
    CONF_ACTIVE_SCAN_INTERVAL,
    CONF_LOW_VOLTAGE_THRESHOLD,
    CONF_OFFLINE_SCAN_INTERVAL,
    CONF_PARKED_POLL_MODE,
    CONF_PARKED_SCAN_INTERVAL,
    LOW_VOLTAGE_MIN_INTERVAL,
    PARKED_MODE_PAUSE,
    PAUSE_VOLTAGE_CHECK_INTERVAL,
    STATE_DRIVING,
    STATE_UNKNOWN,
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
        self.endpoints = [self.active_endpoint]
        self.calls: list[str] = []
        self.device_state: dict[str, Any] | Exception = dict(DEVICE_STATE_DRIVING)
        self.system_summary: dict[str, Any] | Exception = dict(SYSTEM_SUMMARY_NORMAL)
        self.navigation_status: dict[str, Any] | Exception = dict(NAVIGATION_STATUS_RESPONSE)
        self.drive_stats: dict[str, Any] = dict(DRIVE_STATS_RESPONSE)
        self.software_status_event: Any = None

    async def async_get_device_state(self) -> dict[str, Any]:
        self.calls.append("device_state")
        if isinstance(self.device_state, Exception):
            raise self.device_state
        return self.device_state

    async def async_get_system_summary(self) -> dict[str, Any]:
        self.calls.append("system_summary")
        if isinstance(self.system_summary, Exception):
            raise self.system_summary
        return self.system_summary

    async def async_get_navigation_status(self) -> dict[str, Any]:
        self.calls.append("navigation_status")
        if isinstance(self.navigation_status, Exception):
            raise self.navigation_status
        return self.navigation_status

    async def async_get_device_name(self) -> str:
        self.calls.append("device_name")
        return DEVICE_NAME_RESPONSE["name"]

    async def async_get_drive_stats(self, timezone: str = "UTC") -> dict[str, Any]:
        self.calls.append(f"drive_stats:{timezone}")
        return self.drive_stats

    async def async_get_software_status(self) -> dict[str, Any]:
        self.calls.append("software_status")
        if self.software_status_event is not None:
            self.software_status_event.set()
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


async def test_post_drive_sync_retries_until_analysis_settled_and_on_offline_return() -> None:
    """Post-drive sync retries drive_stats while analyzing, and runs again after offline -> parked."""
    hass = HomeAssistant(time_zone="America/New_York")
    entry = ConfigEntry(
        options={
            CONF_PARKED_POLL_MODE: PARKED_MODE_PAUSE,
            CONF_PARKED_SCAN_INTERVAL: 600,
        }
    )
    client = MockGalaxyClient()
    client.device_state = dict(DEVICE_STATE_PARKED)
    analyzing_stats = {
        **DRIVE_STATS_RESPONSE,
        "analysis": {**DRIVE_STATS_RESPONSE["analysis"], "state": "analyzing"},
    }
    client.drive_stats = analyzing_stats

    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]
    await coord.async_config_entry_first_refresh()
    assert coord._parked_post_drive_synced is False  # still analyzing!

    # Next tick retries ONLY drive_stats (+ heartbeat/summary) until settled
    client.calls.clear()
    client.drive_stats = dict(DRIVE_STATS_RESPONSE)  # state = "ready"
    await coord.async_request_refresh()
    assert coord._parked_post_drive_synced is True
    assert "drive_stats:America/New_York" in client.calls
    assert "software_status" not in client.calls

    # Go offline (LAN user drives away) -> clears _parked_post_drive_synced
    client.device_state = StarPilotConnectionError("away")
    await coord.async_request_refresh()
    assert coord.data.online is False
    assert coord._parked_post_drive_synced is False

    # Return home parked -> triggers fresh post-drive sync!
    client.calls.clear()
    client.device_state = dict(DEVICE_STATE_PARKED)
    await coord.async_request_refresh()
    assert any(c.startswith("drive_stats") for c in client.calls)
    assert coord._parked_post_drive_synced is True


async def test_pause_mode_still_checks_voltage_periodically_and_lengthens_backoff() -> None:
    """Pause mode runs periodic 12V safety check so low-voltage backoff activates and lengthens interval."""
    hass = HomeAssistant()
    entry = ConfigEntry(
        options={
            CONF_PARKED_POLL_MODE: PARKED_MODE_PAUSE,
            CONF_PARKED_SCAN_INTERVAL: 600,
            CONF_LOW_VOLTAGE_THRESHOLD: 12.1,
        }
    )
    client = MockGalaxyClient()
    client.device_state = dict(DEVICE_STATE_PARKED)
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]

    # Initial parked sync completes
    await coord.async_config_entry_first_refresh()
    assert coord._parked_post_drive_synced is True

    # Immediate next tick in pause mode -> skipped (paused)
    client.calls.clear()
    await coord.async_request_refresh()
    assert coord.data.parked_polling_paused is True
    assert client.calls == ["device_state"]

    # Simulate 30+ minutes elapsed and USB-C 5.05V bench power -> should NOT trigger 12V backoff!
    coord._last_voltage_check = time.monotonic() - (PAUSE_VOLTAGE_CHECK_INTERVAL + 10)
    client.system_summary = {**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 5.05}
    await coord.async_request_refresh()
    assert coord.data.low_voltage_backoff is False

    # Simulate 30+ minutes elapsed and 12V car battery dropped to 11.75V -> triggers backoff
    coord._last_voltage_check = time.monotonic() - (PAUSE_VOLTAGE_CHECK_INTERVAL + 10)
    client.system_summary = dict(SYSTEM_SUMMARY_LOW_BATTERY)
    client.calls.clear()
    await coord.async_request_refresh()
    assert "system_summary" in client.calls
    assert coord.data.low_voltage_backoff is True
    assert coord.update_interval >= timedelta(seconds=LOW_VOLTAGE_MIN_INTERVAL)


async def test_unknown_state_preserves_parked_interval_and_optional_errors_stay_online() -> None:
    """state: null keeps parked interval; optional endpoint errors keep car online and short-circuit."""
    hass = HomeAssistant()
    entry = ConfigEntry(
        options={
            CONF_ACTIVE_SCAN_INTERVAL: 30,
            CONF_PARKED_SCAN_INTERVAL: 600,
            CONF_OFFLINE_SCAN_INTERVAL: 120,
        }
    )
    client = MockGalaxyClient()
    client.device_state = dict(DEVICE_STATE_PARKED)
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]
    await coord.async_config_entry_first_refresh()

    # Transient null state keeps parked interval
    client.calls.clear()
    client.device_state = {"state": None, "maxAgeMs": 0}
    await coord.async_request_refresh()
    assert coord.data.vehicle_state == STATE_UNKNOWN
    assert coord.update_interval == timedelta(seconds=600)
    assert client.calls == ["device_state"]

    # Optional endpoint connection errors do NOT mark an online car offline,
    # and short-circuit remaining optional calls after 2 consecutive failures
    client.calls.clear()
    client.device_state = dict(DEVICE_STATE_DRIVING)
    client.system_summary = StarPilotConnectionError("slow optional endpoint")
    client.navigation_status = StarPilotConnectionError("slow nav endpoint")
    coord._force_full_next = True
    await coord.async_request_refresh()
    assert coord.data.online is True
    assert coord.data.vehicle_state == STATE_DRIVING
    assert "drive_stats:America/New_York" not in client.calls

    # Heartbeat error (429 / generic StarPilotError) is handled without crashing
    client.device_state = StarPilotRateLimitError("slow down", retry_after=90.0)
    await coord.async_request_refresh()
    assert coord.update_interval == timedelta(seconds=90)

    client.device_state = StarPilotError("malformed heartbeat json")
    await coord.async_request_refresh()
    assert coord.data.online is False


async def test_transient_auth_error_retries_once_before_reauth_and_driving_parked_confirm() -> None:
    """After initial setup, 1 transient auth error retries before raising ConfigEntryAuthFailed."""
    hass = HomeAssistant()
    entry = ConfigEntry(options={CONF_PARKED_POLL_MODE: PARKED_MODE_PAUSE})
    client = MockGalaxyClient()
    client.device_state = dict(DEVICE_STATE_DRIVING)
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]
    await coord.async_config_entry_first_refresh()
    assert coord.data.online is True

    # Transition driving -> parked with unchanged routeId triggers 1 confirming check before settling
    client.device_state = dict(DEVICE_STATE_PARKED)
    await coord.async_request_refresh()
    assert coord._parked_post_drive_synced is False
    await coord.async_request_refresh()
    assert coord._parked_post_drive_synced is True

    # First transient auth error after setup keeps cached data; second consecutive triggers reauth
    client.device_state = StarPilotAuthError("transient gateway hiccup")
    await coord.async_request_refresh()
    with pytest.raises(ConfigEntryAuthFailed):
        await coord.async_request_refresh()


async def test_optional_endpoint_auth_error_triggers_reauth() -> None:
    """StarPilotAuthError from an optional endpoint still raises ConfigEntryAuthFailed on setup."""
    hass = HomeAssistant()
    entry = ConfigEntry()
    client = MockGalaxyClient()
    client.system_summary = StarPilotAuthError("Session invalidated")
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]

    with pytest.raises(ConfigEntryAuthFailed):
        await coord.async_config_entry_first_refresh()


async def test_software_followup_refreshes_run_and_cancel_cleanly() -> None:
    """Scheduled software follow-up refreshes poll software_status and cancel cleanly on unload."""
    import asyncio

    hass = HomeAssistant()
    entry = ConfigEntry()
    client = MockGalaxyClient()
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]
    await coord.async_config_entry_first_refresh()

    client.calls.clear()
    coord.schedule_software_followup_refreshes(delays=(0.0, 0.0))
    task = coord._software_followup_task
    assert task is not None
    await asyncio.wait_for(task, timeout=2.0)
    assert client.calls.count("software_status") == 2

    # Schedule a long follow-up and verify cancel cleans it up without error
    coord.schedule_software_followup_refreshes(delays=(10.0, 20.0))
    task = coord._software_followup_task
    assert task is not None and not task.done()
    coord.async_cancel_pending_tasks()
    await asyncio.sleep(0)
    assert task.cancelled()


async def test_transient_voltage_sag_filter_ignores_single_drop_and_confirms_sustained() -> None:
    """Single-sample cranking/shutdown dips are ignored; sustained or gradual drains are accepted."""
    hass = HomeAssistant()
    entry = ConfigEntry(options={CONF_LOW_VOLTAGE_THRESHOLD: 12.0})
    client = MockGalaxyClient()
    client.device_state = dict(DEVICE_STATE_PARKED)
    coord = StarPilotDataUpdateCoordinator(hass, client, entry)  # type: ignore[arg-type]

    # 1. Cold-start extreme dip (< 11.5V) is held pending 2nd-sample confirmation
    coord._apply_system_summary({**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 11.32}, 100.0)
    assert "batteryVoltage" not in coord._cached.system_summary
    assert coord._pending_low_voltage == 11.32

    # Next reading recovers to healthy 12.74V -> pending dip cleared and healthy value accepted
    coord._apply_system_summary({**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 12.74}, 130.0)
    assert coord._cached.system_summary["batteryVoltage"] == 12.74
    assert coord._pending_low_voltage is None

    # 2. Sudden single-sample shutdown/harness dip (12.74V -> 11.32V) is ignored; 12.74V preserved
    coord._apply_system_summary({**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 11.32}, 160.0)
    assert coord._cached.system_summary["batteryVoltage"] == 12.74
    assert coord._pending_low_voltage == 11.32

    # If the car powers off right after, offline clears pending state without polluting 12.74V
    coord._mark_offline("shutdown")
    assert coord._pending_low_voltage is None
    assert coord._cached.system_summary["batteryVoltage"] == 12.74

    # 3. Sustained low voltage (two consecutive readings < 12.0V) IS accepted on sample #2
    coord._apply_system_summary({**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 11.32}, 200.0)
    assert coord._cached.system_summary["batteryVoltage"] == 12.74  # sample #1 held
    coord._apply_system_summary({**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 11.30}, 230.0)
    assert coord._cached.system_summary["batteryVoltage"] == 11.30  # sample #2 confirmed!
    assert coord._pending_low_voltage is None

    # 4. Gradual real drain (12.30V -> 11.85V, delta < 0.8V) is accepted immediately on sample #1
    coord._apply_system_summary({**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 12.30}, 260.0)
    coord._apply_system_summary({**SYSTEM_SUMMARY_NORMAL, "batteryVoltage": 11.85}, 290.0)
    assert coord._cached.system_summary["batteryVoltage"] == 11.85
