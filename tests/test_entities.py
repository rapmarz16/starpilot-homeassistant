"""Tests for all StarPilot Home Assistant entity platforms."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.starpilot.binary_sensor import (
    BINARY_SENSOR_DESCRIPTIONS,
    StarPilotBinarySensor,
)
from custom_components.starpilot.button import BUTTON_DESCRIPTIONS, StarPilotButton
from custom_components.starpilot.camera import CAMERA_DESCRIPTIONS, StarPilotParkedCamera
from custom_components.starpilot.const import STATE_DRIVING, STATE_OFFLINE, STATE_PARKED
from custom_components.starpilot.coordinator import StarPilotData
from custom_components.starpilot.device_tracker import StarPilotDeviceTracker
from custom_components.starpilot.image import StarPilotLatestSentryImage
from custom_components.starpilot.sensor import SENSOR_DESCRIPTIONS, StarPilotSensor
from custom_components.starpilot.switch import (
    SWITCH_DESCRIPTIONS,
    StarPilotSentryAlertSwitch,
)
from custom_components.starpilot.update import (
    StarPilotAgnosUpdateEntity,
    StarPilotSoftwareUpdateEntity,
)

from .fixtures import (
    CRASH_REPORTS_RESPONSE,
    DRIVE_STATS_RESPONSE,
    GALAXY_STATUS_RESPONSE,
    MAP_STATUS_RESPONSE,
    MODEL_STATUS_RESPONSE,
    NAVIGATION_STATUS_RESPONSE,
    SENTRY_EVENTS_RESPONSE,
    SENTRY_NOTIFICATIONS_RESPONSE,
    SOFTWARE_STATUS_RESPONSE,
    SYSTEM_SUMMARY_NORMAL,
)


def _populated_data(*, online: bool = True, vehicle_state: str = STATE_DRIVING) -> StarPilotData:
    return StarPilotData(
        online=online,
        active_endpoint="firestar_link",
        vehicle_state=vehicle_state,
        device_name="My Civic",
        device_type="tici",
        last_seen=datetime(2026, 12, 29, 18, 0, tzinfo=timezone.utc),
        device_state={"state": vehicle_state},
        system_summary=dict(SYSTEM_SUMMARY_NORMAL),
        drive_stats=dict(DRIVE_STATS_RESPONSE),
        software_status=dict(SOFTWARE_STATUS_RESPONSE),
        model_status=dict(MODEL_STATUS_RESPONSE),
        map_status=dict(MAP_STATUS_RESPONSE),
        navigation_status=dict(NAVIGATION_STATUS_RESPONSE),
        sentry_events=dict(SENTRY_EVENTS_RESPONSE),
        sentry_notifications=dict(SENTRY_NOTIFICATIONS_RESPONSE),
        crash_reports=dict(CRASH_REPORTS_RESPONSE),
        galaxy_status=dict(GALAXY_STATUS_RESPONSE),
    )


def _fake_coordinator(data: StarPilotData) -> SimpleNamespace:
    client = SimpleNamespace(
        async_software_action=AsyncMock(return_value={}),
        async_clear_navigation_destination=AsyncMock(return_value={}),
        async_set_sentry_alert=AsyncMock(
            return_value={"alerts": {"motion": False, "battery": False}}
        ),
        async_get_sentry_image=AsyncMock(return_value=b"\xff\xd8\xffSENTRY"),
        async_capture_camera_snapshot=AsyncMock(return_value=b"\xff\xd8\xffSNAP"),
    )
    coord = SimpleNamespace(
        entry=ConfigEntry(unique_id="starpilot_AbCdEfGh12345678", title="My Civic"),
        data=data,
        client=client,
        async_request_full_refresh=AsyncMock(),
        async_set_updated_data=lambda d: setattr(coord, "data", d),
    )
    return coord


async def test_all_sensors_values_and_offline_restoration() -> None:
    """Verify every sensor computes expected values and restores persistent state offline."""
    coord = _fake_coordinator(_populated_data())
    sensors = {d.key: StarPilotSensor(coord, d) for d in SENSOR_DESCRIPTIONS}  # type: ignore[arg-type]

    assert sensors["vehicle_state"].native_value == STATE_DRIVING
    assert sensors["total_distance"].native_value == 1254.32
    assert sensors["total_duration"].native_value == 900.0
    assert sensors["total_drives"].native_value == 62
    assert sensors["total_engaged_percent"].native_value == 85.0
    assert sensors["total_aol_percent"].native_value == 95.0
    assert sensors["week_distance"].native_value == 77.4
    assert sensors["week_engaged_percent"].native_value == 86.5
    assert sensors["last_drive_distance"].native_value == 24.8
    assert sensors["last_drive_duration"].native_value == 20.0
    assert sensors["last_drive_engaged_percent"].native_value == 88.0
    assert sensors["last_drive_aol_percent"].native_value == 97.0
    assert sensors["last_drive_distracted"].native_value == 1
    assert sensors["last_drive_unresponsive"].native_value == 0
    assert sensors["last_drive_model"].native_value == "StarModel v3"
    assert sensors["battery_voltage"].native_value == 12.65
    assert sensors["cpu_temp"].native_value == 58.2
    assert sensors["gpu_temp"].native_value == 54.1
    assert sensors["hotspot_temp"].native_value == 61.5
    assert sensors["storage_used_percent"].native_value == 40.0
    assert sensors["recording_storage_used_percent"].native_value == 50.0
    assert sensors["active_model"].native_value == "StarModel v3"
    assert sensors["software_branch"].native_value == "release"
    assert sensors["crash_report_count"].native_value == 1
    assert sensors["map_status"].native_value == "ready"
    assert sensors["navigation_status"].native_value == "guiding"
    assert sensors["navigation_destination"].native_value == "Office"
    assert sensors["sentry_event_count"].native_value == 2
    assert sensors["latest_sentry_event"].native_value == "alarm"

    # Device info sanity check
    dev_info = sensors["total_distance"].device_info
    assert dev_info.name == "My Civic"
    assert dev_info.sw_version == "StarPilot 2026.12"

    # Cold-start offline restoration (no coordinator stats yet, restored from HA DB)
    empty_offline = StarPilotData(online=False, vehicle_state=STATE_OFFLINE)
    offline_coord = _fake_coordinator(empty_offline)
    desc_total = next(d for d in SENSOR_DESCRIPTIONS if d.key == "total_distance")
    restored_sensor = StarPilotSensor(offline_coord, desc_total)  # type: ignore[arg-type]
    restored_sensor._last_sensor_data = SimpleNamespace(native_value=1254.32)
    await restored_sensor.async_added_to_hass()
    assert restored_sensor.native_value == 1254.32


def test_binary_sensors() -> None:
    """Binary sensors reflect online, driving, update available, and battery protection."""
    data = _populated_data(online=True, vehicle_state=STATE_DRIVING)
    data.low_voltage_backoff = True
    data.parked_polling_paused = False
    coord = _fake_coordinator(data)

    bins = {d.key: StarPilotBinarySensor(coord, d) for d in BINARY_SENSOR_DESCRIPTIONS}  # type: ignore[arg-type]
    assert bins["online"].is_on is True
    assert bins["driving"].is_on is True
    assert bins["update_available"].is_on is True
    assert bins["low_voltage_backoff"].is_on is True
    assert bins["parked_polling_paused"].is_on is False


async def test_device_tracker_live_and_restored() -> None:
    """Device tracker exposes live GPS and restores parked pin when offline."""
    coord = _fake_coordinator(_populated_data())
    tracker = StarPilotDeviceTracker(coord)  # type: ignore[arg-type]
    assert tracker.latitude == 37.7812
    assert tracker.longitude == -122.4055
    assert tracker.location_accuracy == 6
    assert tracker.extra_state_attributes["bearing"] == 142.3

    offline_coord = _fake_coordinator(StarPilotData(online=False, vehicle_state=STATE_OFFLINE))
    restored = StarPilotDeviceTracker(offline_coord)  # type: ignore[arg-type]
    restored._last_state = SimpleNamespace(
        attributes={"latitude": 40.7128, "longitude": -74.006, "gps_accuracy": 12}
    )
    await restored.async_added_to_hass()
    assert restored.latitude == 40.7128
    assert restored.longitude == -74.006
    assert restored.location_accuracy == 12


async def test_update_entities_and_install() -> None:
    """Update entities report StarPilot & AGNOS updates and trigger parked install."""
    coord = _fake_coordinator(_populated_data(vehicle_state=STATE_PARKED))
    sw = StarPilotSoftwareUpdateEntity(coord)  # type: ignore[arg-type]
    agnos = StarPilotAgnosUpdateEntity(coord)  # type: ignore[arg-type]

    assert sw.installed_version == "StarPilot 2026.12 (abcdef1)"
    assert sw.latest_version == "Update available (release)"
    assert sw.in_progress is False
    assert agnos.latest_version == "AGNOS update (agnos-13)"

    await sw.async_install(version=None, backup=False)
    coord.client.async_software_action.assert_awaited_once_with("install", branch="release")
    coord.async_request_full_refresh.assert_awaited_once()


async def test_buttons_and_switches() -> None:
    """Buttons and Sentry switches call safe API actions and guard offline mutations."""
    coord = _fake_coordinator(_populated_data(online=True))
    buttons = {d.key: StarPilotButton(coord, d) for d in BUTTON_DESCRIPTIONS}  # type: ignore[arg-type]

    await buttons["refresh"].async_press()
    await buttons["check_updates"].async_press()
    await buttons["clear_destination"].async_press()
    coord.client.async_software_action.assert_awaited_once_with("check")
    coord.client.async_clear_navigation_destination.assert_awaited_once()

    switches = {d.key: StarPilotSentryAlertSwitch(coord, d) for d in SWITCH_DESCRIPTIONS}  # type: ignore[arg-type]
    assert switches["sentry_motion_alerts"].is_on is True
    assert switches["sentry_battery_alerts"].is_on is False
    await switches["sentry_motion_alerts"].async_turn_off()
    coord.client.async_set_sentry_alert.assert_awaited_once_with("motion", False)
    assert switches["sentry_motion_alerts"].is_on is False

    # Offline guard on switch mutation & refresh stays available
    coord.data.online = False
    assert buttons["refresh"].available is True
    assert buttons["check_updates"].available is False
    with pytest.raises(HomeAssistantError):
        await switches["sentry_motion_alerts"].async_turn_on()


async def test_sentry_image_and_on_demand_parked_camera() -> None:
    """Sentry image caches JPEG across offline periods; camera enforces parked + voltage guard."""
    hass = HomeAssistant()
    coord = _fake_coordinator(_populated_data(online=True, vehicle_state=STATE_PARKED))

    sentry_img = StarPilotLatestSentryImage(hass, coord)  # type: ignore[arg-type]
    jpg = await sentry_img.async_image()
    assert jpg == b"\xff\xd8\xffSENTRY"
    coord.client.async_get_sentry_image.assert_awaited_once_with(
        "fedcba9876543210fedcba9876543210", "wide"
    )
    # Second call uses cache; even offline returns cached JPEG
    coord.data.online = False
    assert await sentry_img.async_image() == b"\xff\xd8\xffSENTRY"
    assert coord.client.async_get_sentry_image.await_count == 1

    # Camera snapshot: parked & healthy -> captures
    coord.data.online = True
    cam = StarPilotParkedCamera(coord, CAMERA_DESCRIPTIONS[0])  # type: ignore[arg-type]
    snap = await cam.async_camera_image()
    assert snap == b"\xff\xd8\xffSNAP"
    assert cam.extra_state_attributes["on_demand_only"] is True

    # Camera snapshot: driving -> skips live capture and returns cached last image
    coord.data.vehicle_state = STATE_DRIVING
    assert await cam.async_camera_image() == b"\xff\xd8\xffSNAP"
    assert coord.client.async_capture_camera_snapshot.await_count == 1
    assert "parked" in cam.extra_state_attributes["last_error"]

    # Camera snapshot: low-voltage backoff -> skips capture to protect 12V battery
    coord.data.vehicle_state = STATE_PARKED
    coord.data.low_voltage_backoff = True
    assert await cam.async_camera_image() == b"\xff\xd8\xffSNAP"
    assert coord.client.async_capture_camera_snapshot.await_count == 1
    assert "12V" in cam.extra_state_attributes["last_error"]
