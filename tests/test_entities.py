"""Tests for all StarPilot Home Assistant entity platforms."""

from __future__ import annotations

import copy
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from homeassistant.components.update import UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.starpilot.api import GalaxyEndpoint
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
from custom_components.starpilot.text import StarPilotSendDestinationText
from custom_components.starpilot.update import (
    StarPilotAgnosUpdateEntity,
    StarPilotSoftwareUpdateEntity,
)

from .fixtures import (
    CRASH_REPORTS_RESPONSE,
    DRIVE_STATS_RESPONSE,
    FIRESTAR_URL,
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
        system_summary=copy.deepcopy(SYSTEM_SUMMARY_NORMAL),
        drive_stats=copy.deepcopy(DRIVE_STATS_RESPONSE),
        software_status=copy.deepcopy(SOFTWARE_STATUS_RESPONSE),
        model_status=copy.deepcopy(MODEL_STATUS_RESPONSE),
        map_status=copy.deepcopy(MAP_STATUS_RESPONSE),
        navigation_status=copy.deepcopy(NAVIGATION_STATUS_RESPONSE),
        sentry_events=copy.deepcopy(SENTRY_EVENTS_RESPONSE),
        sentry_notifications=copy.deepcopy(SENTRY_NOTIFICATIONS_RESPONSE),
        crash_reports=copy.deepcopy(CRASH_REPORTS_RESPONSE),
        galaxy_status=copy.deepcopy(GALAXY_STATUS_RESPONSE),
    )


def _fake_coordinator(data: StarPilotData, *, voltage_fresh: bool = True) -> SimpleNamespace:
    client = SimpleNamespace(
        endpoints=[GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
        async_software_action=AsyncMock(return_value={}),
        async_set_navigation_destination=AsyncMock(return_value={}),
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
        voltage_is_fresh=voltage_fresh,
        cameras={},
        async_request_full_refresh=AsyncMock(),
        async_refresh_software=AsyncMock(),
        async_refresh_navigation=AsyncMock(),
        schedule_software_followup_refreshes=lambda *args, **kwargs: None,
        async_set_updated_data=lambda d: setattr(coord, "data", d),
    )
    return coord


async def test_sensors_null_safety_and_offline_attr_restoration() -> None:
    """Sensors handle JSON null sub-objects safely and restore both values and attributes."""
    coord = _fake_coordinator(_populated_data())
    sensors = {d.key: StarPilotSensor(coord, d) for d in SENSOR_DESCRIPTIONS}  # type: ignore[arg-type]

    assert sensors["total_distance"].native_value == 1254.32
    assert sensors["last_drive_engaged_percent"].native_value == 88.0
    assert sensors["active_model"].native_value == "StarModel v3"
    assert sensors["last_seen"].entity_description.entity_registry_enabled_default is False
    assert sensors["updater_status"].native_value == "update_ready"
    updater_attrs = sensors["updater_status"].extra_state_attributes
    assert updater_attrs is not None
    assert updater_attrs["target_branch"] == "release"
    assert updater_attrs["last_checked"] is not None

    # Active fast update stage & up-to-date states on updater_status
    coord.data.software_status["updater"]["fast"] = {
        "stage": "fetching",
        "percent": 42,
        "detail": "Downloading update",
    }
    assert sensors["updater_status"].native_value == "fetching (42%)"
    coord.data.software_status["updater"]["fast"] = None
    coord.data.software_status["updater"]["finalizedUpdateReady"] = False
    coord.data.software_status["updater"]["targetChangeFound"] = False
    assert sensors["updater_status"].native_value == "up_to_date"

    # JSON null sub-objects must not crash
    null_data = StarPilotData(
        online=True,
        drive_stats={"totals": None, "week": None, "lastDrive": None, "analysis": None},
        system_summary={"vitals": None, "memory": None, "storage": None, "recordingStorage": None},
        software_status={"installed": None, "updater": None},
        navigation_status={"destination": None},
        galaxy_status={"url": "https://evil.example.com/phish"},
    )
    null_coord = _fake_coordinator(null_data)
    null_coord.client.endpoints = []
    for d in SENSOR_DESCRIPTIONS:
        s = StarPilotSensor(null_coord, d)  # type: ignore[arg-type]
        _ = s.native_value
        _ = s.extra_state_attributes
    # Unvalidated configuration_url is dropped
    assert StarPilotSensor(null_coord, SENSOR_DESCRIPTIONS[0]).device_info.configuration_url is None  # type: ignore[arg-type]

    # Offline restoration preserves both native_value AND extra_state_attributes (prevents blueprint re-fire)
    offline_coord = _fake_coordinator(StarPilotData(online=False, vehicle_state=STATE_OFFLINE))
    desc_ld = next(d for d in SENSOR_DESCRIPTIONS if d.key == "last_drive_distance")
    restored = StarPilotSensor(offline_coord, desc_ld)  # type: ignore[arg-type]
    restored._last_sensor_data = SimpleNamespace(native_value=24.8)
    restored._last_state = SimpleNamespace(
        attributes={"route_id": "00000042--a1b2c3d4e5", "friendly_name": "Ignore me"}
    )
    await restored.async_added_to_hass()
    assert restored.native_value == 24.8
    assert restored.extra_state_attributes == {"route_id": "00000042--a1b2c3d4e5"}


def test_binary_sensors_and_device_tracker() -> None:
    """Binary sensors & device tracker expose expected states."""
    data = _populated_data(online=True, vehicle_state=STATE_DRIVING)
    data.low_voltage_backoff = True
    coord = _fake_coordinator(data)
    bins = {d.key: StarPilotBinarySensor(coord, d) for d in BINARY_SENSOR_DESCRIPTIONS}  # type: ignore[arg-type]
    assert bins["online"].is_on is True
    assert bins["driving"].is_on is True
    assert bins["low_voltage_backoff"].is_on is True

    tracker = StarPilotDeviceTracker(coord)  # type: ignore[arg-type]
    assert tracker.latitude == 37.7812
    assert tracker.longitude == -122.4055


async def test_update_entity_parked_and_finalized_guards() -> None:
    """Update entity ties latest_version to fetch timestamp and enforces parked + finalized guards."""
    coord = _fake_coordinator(_populated_data(vehicle_state=STATE_PARKED))
    sw = StarPilotSoftwareUpdateEntity(coord)  # type: ignore[arg-type]
    agnos = StarPilotAgnosUpdateEntity(coord)  # type: ignore[arg-type]

    assert UpdateEntityFeature.INSTALL in sw.supported_features
    assert "@" in (sw.latest_version or "")
    assert agnos.latest_version == "AGNOS update (agnos-13)"

    await sw.async_install(version=None, backup=False)
    coord.client.async_software_action.assert_awaited_once_with("install", branch="release")
    coord.async_refresh_software.assert_awaited_once()

    # Driving rejects install
    coord.data.vehicle_state = STATE_DRIVING
    with pytest.raises(HomeAssistantError, match="parked"):
        await sw.async_install(version=None, backup=False)

    # Not finalized but targetChangeFound still allows download-and-update via "update"
    coord.data.vehicle_state = STATE_PARKED
    coord.data.software_status["updater"]["finalizedUpdateReady"] = False
    assert UpdateEntityFeature.INSTALL in sw.supported_features
    await sw.async_install(version=None, backup=False)
    coord.client.async_software_action.assert_awaited_with("update", branch="release")

    # Dedicated Check and update button runs "update" while parked
    upd_btn = StarPilotButton(coord, next(d for d in BUTTON_DESCRIPTIONS if d.key == "check_and_update"))  # type: ignore[arg-type]
    assert upd_btn.available is True
    await upd_btn.async_press()
    coord.client.async_software_action.assert_awaited_with("update", branch="release")

    # Neither ready nor found hides INSTALL feature on Update entity
    coord.data.software_status["updater"]["targetChangeFound"] = False
    assert UpdateEntityFeature.INSTALL not in sw.supported_features


async def test_camera_never_wakes_on_view_and_enforces_cooldown_and_stale_voltage() -> None:
    """async_camera_image never triggers live capture; explicit capture enforces guards & cooldown."""
    coord = _fake_coordinator(_populated_data(online=True, vehicle_state=STATE_PARKED))
    cam = StarPilotParkedCamera(coord, CAMERA_DESCRIPTIONS[0])  # type: ignore[arg-type]
    coord.cameras["wide"] = cam

    # Viewing dashboard does NOT wake camera
    assert await cam.async_camera_image() is None
    coord.client.async_capture_camera_snapshot.assert_not_awaited()

    # Explicit capture button works while parked + fresh voltage
    btn = StarPilotButton(coord, next(d for d in BUTTON_DESCRIPTIONS if d.key == "capture_wide_snapshot"))  # type: ignore[arg-type]
    await btn.async_press()
    assert await cam.async_camera_image() == b"\xff\xd8\xffSNAP"
    assert coord.client.async_capture_camera_snapshot.await_count == 1

    # Immediate second call hits 60s cooldown (reuses cached JPEG without waking camera!)
    await cam.async_capture_snapshot()
    assert coord.client.async_capture_camera_snapshot.await_count == 1

    # Stale voltage blocks capture
    coord.voltage_is_fresh = False
    with pytest.raises(HomeAssistantError, match="stale"):
        await cam.async_capture_snapshot(force=True)

    # Low voltage blocks capture
    coord.voltage_is_fresh = True
    coord.data.low_voltage_backoff = True
    with pytest.raises(HomeAssistantError, match="12V"):
        await cam.async_capture_snapshot(force=True)


async def test_sentry_image_missing_timestamp_stable_and_switches() -> None:
    """Sentry image returns None when event has no timestamp (no churn); switches toggle alerts."""
    hass = HomeAssistant()
    data = _populated_data(online=True, vehicle_state=STATE_PARKED)
    data.sentry_events = {
        "events": [{"eventId": "0123456789abcdef0123456789abcdef", "kind": "alarm", "images": ["wide"]}]
    }
    coord = _fake_coordinator(data)

    img = StarPilotLatestSentryImage(hass, coord)  # type: ignore[arg-type]
    assert img.image_last_updated is None
    assert await img.async_image() == b"\xff\xd8\xffSENTRY"

    switches = {d.key: StarPilotSentryAlertSwitch(coord, d) for d in SWITCH_DESCRIPTIONS}  # type: ignore[arg-type]
    await switches["sentry_motion_alerts"].async_turn_off()
    coord.client.async_set_sentry_alert.assert_awaited_once_with("motion", False)


async def test_send_destination_text_entity_resolves_coords_zone_query_and_clear() -> None:
    """Send destination text entity supports coordinates, zones, geocoded queries, and clearing."""
    hass = HomeAssistant()
    hass.states.async_set(
        "zone.work",
        "zoning",
        {"friendly_name": "Work", "latitude": 43.65, "longitude": -79.38},
    )
    coord = _fake_coordinator(_populated_data(online=True, vehicle_state=STATE_PARKED))
    txt = StarPilotSendDestinationText(coord)  # type: ignore[arg-type]
    txt.hass = hass

    assert txt.native_value == "Office"

    # Direct HA zone input
    await txt.async_set_value("zone.work")
    coord.client.async_set_navigation_destination.assert_awaited_with(
        name="Work", latitude=43.65, longitude=-79.38, address=None
    )

    # Direct "lat, lon" input
    await txt.async_set_value("37.7749, -122.4194")
    coord.client.async_set_navigation_destination.assert_awaited_with(
        name="37.77490, -122.41940", latitude=37.7749, longitude=-122.4194, address=None
    )

    # Free-text Nominatim lookup with local proximity bias
    class _FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return [
                {
                    "name": "CN Tower",
                    "display_name": "CN Tower, 290 Bremner Blvd, Toronto, ON",
                    "lat": "43.6426",
                    "lon": "-79.3871",
                }
            ]

    seen_params = {}

    class _FakeSession:
        def get(self, url, params=None, headers=None, allow_redirects=False):
            seen_params.update(params or {})
            return _FakeResp()

    hass._client_session = _FakeSession()
    await txt.async_set_value("CN Tower")
    assert "viewbox" in seen_params
    coord.client.async_set_navigation_destination.assert_awaited_with(
        name="CN Tower",
        latitude=43.6426,
        longitude=-79.3871,
        address="CN Tower, 290 Bremner Blvd, Toronto, ON",
    )

    # Street-address Nominatim result combines house_number + road instead of just "123"
    class _FakeStreetResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return [
                {
                    "name": "",
                    "display_name": "123, Maple Avenue, Springfield",
                    "address": {"house_number": "123", "road": "Maple Avenue"},
                    "lat": "39.7817",
                    "lon": "-89.6501",
                }
            ]

    class _FakeStreetSession:
        def get(self, url, params=None, headers=None, allow_redirects=False):
            return _FakeStreetResp()

    hass._client_session = _FakeStreetSession()
    await txt.async_set_value("123 maple ave")
    coord.client.async_set_navigation_destination.assert_awaited_with(
        name="123 Maple Avenue",
        latitude=39.7817,
        longitude=-89.6501,
        address="123, Maple Avenue, Springfield",
    )

    # Clearing text clears navigation destination
    await txt.async_set_value("   ")
    coord.client.async_clear_navigation_destination.assert_awaited_once()
