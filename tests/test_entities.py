"""Tests for all StarPilot Home Assistant entity platforms."""

from __future__ import annotations

import copy
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from homeassistant.components.update import UpdateEntityFeature
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.starpilot.api import GalaxyEndpoint, StarPilotError
from custom_components.starpilot.binary_sensor import (
    BINARY_SENSOR_DESCRIPTIONS,
    StarPilotBinarySensor,
)
from custom_components.starpilot.button import BUTTON_DESCRIPTIONS, StarPilotButton
from custom_components.starpilot.camera import CAMERA_DESCRIPTIONS, StarPilotParkedCamera
from custom_components.starpilot.const import (
    CONF_GEOCODER_URL,
    STATE_DRIVING,
    STATE_OFFLINE,
    STATE_PARKED,
)
from custom_components.starpilot.coordinator import StarPilotData
from custom_components.starpilot.device_tracker import StarPilotDeviceTracker
from custom_components.starpilot.geocoding import (
    clear_geocode_cache,
    resolve_zone_destination,
)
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
        last_seen=datetime(2026, 12, 29, 18, 0, tzinfo=UTC),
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
    async def _sw_action(action: str, *, branch: str | None = None) -> None:
        await client.async_software_action(action, branch=branch)
        await coord.async_refresh_software()
        coord.schedule_software_followup_refreshes()

    async def _set_nav(
        *, name: str, latitude: float, longitude: float, address: str | None = None
    ) -> None:
        await client.async_set_navigation_destination(
            name=name, latitude=latitude, longitude=longitude, address=address
        )
        await coord.async_refresh_navigation()

    async def _clear_nav() -> None:
        await client.async_clear_navigation_destination()
        await coord.async_refresh_navigation()

    async def _set_sentry(alert_type: str, enabled: bool) -> dict[str, Any]:
        return await client.async_set_sentry_alert(alert_type, enabled)

    coord = SimpleNamespace(
        entry=ConfigEntry(unique_id="starpilot_AbCdEfGh12345678", title="My Civic"),
        data=data,
        client=client,
        voltage_is_fresh=voltage_fresh,
        cameras={},
        async_request_full_refresh=AsyncMock(),
        async_refresh_software=AsyncMock(),
        async_refresh_navigation=AsyncMock(),
        async_software_action=_sw_action,
        async_set_navigation_destination=_set_nav,
        async_clear_navigation_destination=_clear_nav,
        async_set_sentry_alert=_set_sentry,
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

    # H2: Cleared navigation destination & Sentry events while online must NOT revert to restored values
    desc_nav = next(d for d in SENSOR_DESCRIPTIONS if d.key == "navigation_destination")
    nav_coord = _fake_coordinator(
        StarPilotData(online=True, navigation_status={"status": "idle", "destination": None})
    )
    nav_sensor = StarPilotSensor(nav_coord, desc_nav)  # type: ignore[arg-type]
    nav_sensor._last_sensor_data = SimpleNamespace(native_value="Old Office")
    nav_sensor._last_state = SimpleNamespace(attributes={"address": "Old St"})
    await nav_sensor.async_added_to_hass()
    assert nav_sensor.native_value is None
    assert nav_sensor.extra_state_attributes is None

    # M3 & L7: Malformed/huge timestamps, bool values, and string systemTimeMs never crash
    bad_data = StarPilotData(
        online=True,
        drive_stats={
            "totals": {"distanceMeters": True, "durationSeconds": "bad", "aolPercent": "oops"},
            "lastDrive": {"startTime": 999999999999999, "endTime": -5, "distanceMeters": float("nan")},
        },
        system_summary={"batteryVoltage": True, "vitals": {"cpuTempC": "hot"}, "cpuPercent": False},
        sentry_events={"events": [{"eventId": "0123456789abcdef0123456789abcdef", "kind": "alarm", "systemTimeMs": "not-a-number"}]},
    )
    bad_coord = _fake_coordinator(bad_data)
    for d in SENSOR_DESCRIPTIONS:
        s = StarPilotSensor(bad_coord, d)  # type: ignore[arg-type]
        _ = s.native_value
        _ = s.extra_state_attributes
    assert StarPilotSensor(bad_coord, next(d for d in SENSOR_DESCRIPTIONS if d.key == "battery_voltage")).native_value is None  # type: ignore[arg-type]


async def test_binary_sensors_and_device_tracker() -> None:
    """Binary sensors & device tracker expose expected states, restoration, and snapshot readiness."""
    data = _populated_data(online=True, vehicle_state=STATE_DRIVING)
    data.low_voltage_backoff = True
    coord = _fake_coordinator(data)
    bins = {d.key: StarPilotBinarySensor(coord, d) for d in BINARY_SENSOR_DESCRIPTIONS}  # type: ignore[arg-type]
    assert bins["online"].is_on is True
    assert bins["driving"].is_on is True
    assert bins["low_voltage_backoff"].is_on is True
    assert bins["parked_snapshot_available"].is_on is False

    # M9: update_available restores previous 'on' state while offline after restart
    off_coord = _fake_coordinator(StarPilotData(online=False, vehicle_state=STATE_OFFLINE))
    upd_bin = StarPilotBinarySensor(off_coord, next(d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == "update_available"))  # type: ignore[arg-type]
    upd_bin._last_state = SimpleNamespace(state="on")
    await upd_bin.async_added_to_hass()
    assert upd_bin.is_on is True

    tracker = StarPilotDeviceTracker(coord)  # type: ignore[arg-type]
    assert tracker.latitude == 37.7812
    assert tracker.longitude == -122.4055


async def test_update_entity_parked_and_finalized_guards() -> None:
    """Update entity uses stable latest_version, bool in_progress + update_percentage, and low-12V guard."""
    coord = _fake_coordinator(_populated_data(vehicle_state=STATE_PARKED))
    sw = StarPilotSoftwareUpdateEntity(coord)  # type: ignore[arg-type]
    agnos = StarPilotAgnosUpdateEntity(coord)  # type: ignore[arg-type]

    assert UpdateEntityFeature.INSTALL in sw.supported_features
    assert sw.latest_version == "Ready (release)"
    assert sw.in_progress is False
    assert sw.update_percentage is None
    assert agnos.latest_version == "AGNOS update (agnos-13)"

    # M4: in_progress is strictly bool, percentage is exposed via update_percentage
    coord.data.software_status["updater"]["fast"] = {"stage": "fetching", "percent": 55}
    assert sw.in_progress is True
    assert sw.update_percentage == 55
    coord.data.software_status["updater"]["fast"] = None

    await sw.async_install(version=None, backup=False)
    coord.client.async_software_action.assert_awaited_once_with("install", branch="release")
    coord.async_refresh_software.assert_awaited_once()

    # Driving rejects install
    coord.data.vehicle_state = STATE_DRIVING
    with pytest.raises(HomeAssistantError, match="parked"):
        await sw.async_install(version=None, backup=False)

    # Low 12V battery backoff blocks BOTH UpdateEntity.async_install and Check & Update button
    coord.data.vehicle_state = STATE_PARKED
    coord.data.low_voltage_backoff = True
    with pytest.raises(HomeAssistantError, match="12V"):
        await sw.async_install(version=None, backup=False)
    upd_btn = StarPilotButton(coord, next(d for d in BUTTON_DESCRIPTIONS if d.key == "check_and_update"))  # type: ignore[arg-type]
    assert upd_btn.available is False
    with pytest.raises(HomeAssistantError, match="12V"):
        await upd_btn.async_press()
    coord.data.low_voltage_backoff = False

    # Not finalized but targetChangeFound still allows download-and-update via "update"
    coord.data.software_status["updater"]["finalizedUpdateReady"] = False
    assert UpdateEntityFeature.INSTALL in sw.supported_features
    await sw.async_install(version=None, backup=False)
    coord.client.async_software_action.assert_awaited_with("update", branch="release")

    # Dedicated Check and update button runs "update" while parked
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
    assert cam.has_cached_image is True
    assert await cam.async_camera_image() == b"\xff\xd8\xffSNAP"
    assert coord.client.async_capture_camera_snapshot.await_count == 1

    # Immediate second call hits 60s cooldown (reuses cached JPEG without waking camera!)
    await cam.async_capture_snapshot()
    assert coord.client.async_capture_camera_snapshot.await_count == 1

    # M6: Failed capture also activates cooldown so repeated failed wakeups are blocked
    fail_coord = _fake_coordinator(_populated_data(online=True, vehicle_state=STATE_PARKED))
    fail_coord.client.async_capture_camera_snapshot = AsyncMock(
        side_effect=StarPilotError("camera busy")
    )
    fail_cam = StarPilotParkedCamera(fail_coord, CAMERA_DESCRIPTIONS[0])  # type: ignore[arg-type]
    with pytest.raises(HomeAssistantError, match="camera busy"):
        await fail_cam.async_capture_snapshot()
    with pytest.raises(HomeAssistantError, match="cooldown"):
        await fail_cam.async_capture_snapshot()
    assert fail_coord.client.async_capture_camera_snapshot.await_count == 1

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

    # M6: Newer event while offline must NOT return the previous event's photo
    coord.data.online = False
    coord.data.sentry_events = {
        "events": [{"eventId": "fedcba9876543210fedcba9876543210", "kind": "alarm", "images": ["wide"]}]
    }
    assert await img.async_image() is None
    coord.data.online = True

    switches = {d.key: StarPilotSentryAlertSwitch(coord, d) for d in SWITCH_DESCRIPTIONS}  # type: ignore[arg-type]
    await switches["sentry_motion_alerts"].async_turn_off()
    coord.client.async_set_sentry_alert.assert_awaited_once_with("motion", False)


async def test_send_destination_text_entity_resolves_coords_zone_query_and_clear(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Send destination text entity supports coordinates, zones, geocoded queries, and clearing."""
    clear_geocode_cache()
    monkeypatch.setattr("custom_components.starpilot.geocoding._MIN_REQUEST_INTERVAL", 0.0)
    hass = HomeAssistant()
    hass.states.async_set(
        "zone.work",
        "zoning",
        {"friendly_name": "Work", "latitude": 39.78, "longitude": -89.65},
    )
    hass.states.async_set(
        "person.alice",
        "home",
        {"friendly_name": "Alice", "latitude": 39.78, "longitude": -89.65},
    )
    # H8: Non-zone entities are rejected by resolve_zone_destination
    with pytest.raises(HomeAssistantError, match="zone\\.\\*"):
        resolve_zone_destination(hass, "person.alice")

    coord = _fake_coordinator(_populated_data(online=True, vehicle_state=STATE_PARKED))
    txt = StarPilotSendDestinationText(coord)  # type: ignore[arg-type]
    txt.hass = hass

    assert txt.native_value == "Office"

    # Direct HA zone input
    await txt.async_set_value("zone.work")
    coord.client.async_set_navigation_destination.assert_awaited_with(
        name="Work", latitude=39.78, longitude=-89.65, address=None
    )

    # Direct "lat, lon" input
    await txt.async_set_value("37.7749, -122.4194")
    coord.client.async_set_navigation_destination.assert_awaited_with(
        name="37.77490, -122.41940", latitude=37.7749, longitude=-122.4194, address=None
    )

    # Free-text Nominatim lookup with coarsened regional proximity bias & caching
    class _FakeResp:
        status = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def json(self, content_type=None):
            return [
                {
                    "name": "City Hall",
                    "display_name": "City Hall, 100 Center Plaza, Springfield",
                    "lat": "39.7817",
                    "lon": "-89.6501",
                }
            ]

    seen_params: dict[str, str] = {}
    http_calls = 0

    class _FakeSession:
        def get(self, url, params=None, headers=None, allow_redirects=False):
            nonlocal http_calls
            http_calls += 1
            seen_params.update(params or {})
            return _FakeResp()

    hass._client_session = _FakeSession()
    await txt.async_set_value("City Hall")
    assert "viewbox" in seen_params
    # Coarsened to 2 decimals around 0.1-deg grid (not exact 4-decimal GPS)
    assert all(len(part.split(".")[1]) == 2 for part in seen_params["viewbox"].split(","))
    coord.client.async_set_navigation_destination.assert_awaited_with(
        name="City Hall",
        latitude=39.7817,
        longitude=-89.6501,
        address="City Hall, 100 Center Plaza, Springfield",
    )
    # Repeat query hits in-memory cache without another HTTP request
    await txt.async_set_value("city hall")
    assert http_calls == 1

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

    # Disabling external geocoder in options blocks Nominatim but still allows zones/coords
    coord.entry.options[CONF_GEOCODER_URL] = ""
    with pytest.raises(HomeAssistantError, match="disabled"):
        await txt.async_set_value("Coffee Shop")
    await txt.async_set_value("zone.work")

    # Clearing text clears navigation destination
    await txt.async_set_value("   ")
    coord.client.async_clear_navigation_destination.assert_awaited_once()
