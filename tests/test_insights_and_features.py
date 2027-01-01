"""Tests for journey ETA/arriving, health hysteresis, drive events, custom card, and mDNS lite."""

from __future__ import annotations

from ipaddress import IPv4Address
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.starpilot.api import (
    StarPilotAuthError,
    StarPilotConnectionError,
)
from custom_components.starpilot.binary_sensor import (
    BINARY_SENSOR_DESCRIPTIONS,
    StarPilotBinarySensor,
)
from custom_components.starpilot.config_flow import StarPilotConfigFlow
from custom_components.starpilot.const import (
    CONF_ARRIVAL_LEAD_MINUTES,
    CONF_CONNECTION_MODE,
    CONF_DEVICE_NAME,
    CONF_FALLBACK_HOST,
    CONF_FALLBACK_MODE,
    CONF_HOST,
    CONF_PORT,
    CONF_WEBHOOK_ID,
    CONN_LOCAL,
    CONN_ZEROG,
    DOMAIN,
    EVENT_DRIVE_FINISHED,
    FALLBACK_NONE,
    STATE_DRIVING,
    STATE_PARKED,
)
from custom_components.starpilot.coordinator import (
    StarPilotData,
    StarPilotDataUpdateCoordinator,
)
from custom_components.starpilot.event import StarPilotDriveEventEntity
from custom_components.starpilot.frontend import (
    CARD_JS_EXTRA_URL,
    async_sync_frontend,
)
from custom_components.starpilot.insights import (
    HealthMonitor,
    JourneyTracker,
    haversine_meters,
)
from custom_components.starpilot.sensor import SENSOR_DESCRIPTIONS, StarPilotSensor

from .fixtures import (
    DRIVE_STATS_RESPONSE,
    SYSTEM_SUMMARY_NORMAL,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
HOME = (37.7749, -122.4194)


def test_journey_tracker_navigation_and_gps_closing_eta() -> None:
    """JourneyTracker uses nav ETA when heading home, ignores non-home nav, and falls back to GPS."""
    tracker = JourneyTracker()

    # 1. Start away from home (~5 km north) navigating to a non-home destination -> no arrival
    away_pos = (37.8200, -122.4194)
    other_dest = (37.7000, -122.4194)
    snap = tracker.update(
        100.0,
        vehicle_state=STATE_DRIVING,
        navigation_status={
            "location": {"latitude": away_pos[0], "longitude": away_pos[1]},
            "destination": {"latitude": other_dest[0], "longitude": other_dest[1]},
            "instruction": {"remainingDurationSeconds": 180},
        },
        home_center=HOME,
        lead_seconds=300.0,
    )
    assert snap.away is True
    assert snap.eta_seconds is None
    assert snap.arriving is False

    # 2. Navigating directly to home with 240s remaining -> arriving = True via navigation
    snap = tracker.update(
        130.0,
        vehicle_state=STATE_DRIVING,
        navigation_status={
            "location": {"latitude": 37.8000, "longitude": -122.4194},
            "destination": {"latitude": HOME[0], "longitude": HOME[1]},
            "instruction": {"remainingDurationSeconds": 240},
        },
        home_center=HOME,
        lead_seconds=300.0,
    )
    assert snap.eta_seconds == 240.0
    assert snap.eta_source == "navigation"
    assert snap.arriving is True

    # 3. Enter home radius -> clears arriving and eta_seconds, marks away = False
    snap = tracker.update(
        200.0,
        vehicle_state=STATE_DRIVING,
        navigation_status={"location": {"latitude": HOME[0], "longitude": HOME[1]}},
        home_center=HOME,
        lead_seconds=300.0,
    )
    assert snap.away is False
    assert snap.arriving is False
    assert snap.eta_seconds is None

    # 4. GPS closing-speed fallback (no active nav): monotonic closing over >=45s triggers arriving
    gps_tracker = JourneyTracker()
    # Move from ~2.0 km -> ~1.5 km -> ~1.0 km over 60 seconds (~16.7 m/s)
    points = [
        (1000.0, 37.7930),
        (1030.0, 37.7885),
        (1060.0, 37.7840),
    ]
    for ts, lat in points:
        snap = gps_tracker.update(
            ts,
            vehicle_state=STATE_DRIVING,
            navigation_status={"location": {"latitude": lat, "longitude": HOME[1]}},
            home_center=HOME,
            lead_seconds=300.0,
        )
    assert snap.eta_source == "gps_trend"
    assert snap.eta_seconds is not None and snap.eta_seconds < 300.0
    assert snap.arriving is True
    assert haversine_meters(HOME, (37.7840, HOME[1])) > 900.0

    # 5. Offline reset clears arriving and ETA
    off = gps_tracker.reset_offline()
    assert off.arriving is False
    assert off.eta_seconds is None


def test_health_monitor_hysteresis_and_hold_timers() -> None:
    """HealthMonitor requires sustained violations before alerting and recovery slack to clear."""
    mon = HealthMonitor()

    # Thermal spike for 60s (<120s hold) -> no alert yet
    hot = {"vitals": {"cpuTempC": 96.5}, "batteryVoltage": 12.6, "storage": {"freeGiB": 10.0}}
    assert mon.update(0.0, vehicle_state=STATE_PARKED, system_summary=hot, low_voltage_threshold=12.0) == ()
    assert mon.update(60.0, vehicle_state=STATE_PARKED, system_summary=hot, low_voltage_threshold=12.0) == ()
    # Sustained >=120s -> overheating triggers
    assert mon.update(125.0, vehicle_state=STATE_PARKED, system_summary=hot, low_voltage_threshold=12.0) == ("overheating",)
    # Deadband (88°C, above 85°C cool threshold) -> stays active
    warm = {**hot, "vitals": {"cpuTempC": 88.0}}
    assert mon.update(160.0, vehicle_state=STATE_PARKED, system_summary=warm, low_voltage_threshold=12.0) == ("overheating",)
    # Cool (<=85°C) -> clears cleanly
    cool = {**hot, "vitals": {"cpuTempC": 84.0}}
    assert mon.update(200.0, vehicle_state=STATE_PARKED, system_summary=cool, low_voltage_threshold=12.0) == ()

    # Parked 12V low battery (ignores 5V USB bench power, requires 600s hold, clears on driving or +0.3V)
    usb = {"vitals": {"cpuTempC": 50.0}, "batteryVoltage": 5.05, "storage": {"freeGiB": 10.0}}
    assert mon.update(300.0, vehicle_state=STATE_PARKED, system_summary=usb, low_voltage_threshold=12.0) == ()
    assert mon.update(1000.0, vehicle_state=STATE_PARKED, system_summary=usb, low_voltage_threshold=12.0) == ()

    low_v = {"vitals": {"cpuTempC": 50.0}, "batteryVoltage": 11.7, "storage": {"freeGiB": 10.0}}
    assert mon.update(1100.0, vehicle_state=STATE_PARKED, system_summary=low_v, low_voltage_threshold=12.0) == ()
    assert mon.update(1705.0, vehicle_state=STATE_PARKED, system_summary=low_v, low_voltage_threshold=12.0) == ("low_battery",)
    # 12.1V is inside +0.3V deadband (needs >= 12.3V) -> stays active
    mid_v = {**low_v, "batteryVoltage": 12.1}
    assert mon.update(1750.0, vehicle_state=STATE_PARKED, system_summary=mid_v, low_voltage_threshold=12.0) == ("low_battery",)
    # Driving clears parked battery alert immediately
    assert mon.update(1800.0, vehicle_state=STATE_DRIVING, system_summary=mid_v, low_voltage_threshold=12.0) == ()

    # Low storage (<2 GiB for 600s; clears at >=4 GiB)
    low_disk = {"vitals": {"cpuTempC": 50.0}, "batteryVoltage": 12.7, "storage": {"freeGiB": 1.5}}
    assert mon.update(2000.0, vehicle_state=STATE_PARKED, system_summary=low_disk, low_voltage_threshold=12.0) == ()
    assert mon.update(2610.0, vehicle_state=STATE_PARKED, system_summary=low_disk, low_voltage_threshold=12.0) == ("low_storage",)
    mid_disk = {**low_disk, "storage": {"freeGiB": 3.0}}
    assert mon.update(2700.0, vehicle_state=STATE_PARKED, system_summary=mid_disk, low_voltage_threshold=12.0) == ("low_storage",)
    ok_disk = {**low_disk, "storage": {"freeGiB": 4.2}}
    assert mon.update(2750.0, vehicle_state=STATE_PARKED, system_summary=ok_disk, low_voltage_threshold=12.0) == ()


async def test_drive_event_entity_and_eta_health_entities_via_zerog() -> None:
    """ZeroG pushes drive ETA/arriving/needs_attention entities and fire drive finished event once per route."""
    hass = HomeAssistant()
    hass.states.async_set(
        "zone.home",
        "zoning",
        {"latitude": HOME[0], "longitude": HOME[1], "radius": 100},
    )
    entry = ConfigEntry(
        entry_id="zg_1",
        unique_id="starpilot_zerog_12345678",
        title="My Car",
        data={
            CONF_CONNECTION_MODE: CONN_ZEROG,
            CONF_WEBHOOK_ID: "a" * 64,
            CONF_DEVICE_NAME: "My Car",
            CONF_FALLBACK_MODE: FALLBACK_NONE,
        },
        options={CONF_ARRIVAL_LEAD_MINUTES: 5},
    )
    coord = StarPilotDataUpdateCoordinator(hass, None, entry)

    drive_ev_entity = StarPilotDriveEventEntity(coord)
    await drive_ev_entity.async_added_to_hass()

    eta_sensor = StarPilotSensor(
        coord, next(d for d in SENSOR_DESCRIPTIONS if d.key == "eta_home")
    )
    arriving_bin = StarPilotBinarySensor(
        coord, next(d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == "arriving")
    )
    attention_bin = StarPilotBinarySensor(
        coord, next(d for d in BINARY_SENSOR_DESCRIPTIONS if d.key == "needs_attention")
    )

    # First parked push seeds routeId without firing a historical finished-drive event
    coord.async_handle_zerog_push(
        {
            "schema_version": 1,
            "source": "zerog",
            "vehicle_state": STATE_PARKED,
            "driving": False,
            "galaxy": {
                "system_summary": SYSTEM_SUMMARY_NORMAL,
                "drive_stats": DRIVE_STATS_RESPONSE,
            },
        }
    )
    assert drive_ev_entity._last_event_type is None
    assert not [e for e in hass.bus.fired if e.event_type == EVENT_DRIVE_FINISHED]

    # Driving home with 180s nav ETA -> eta_home = 3 min, arriving = True
    coord.async_handle_zerog_push(
        {
            "schema_version": 1,
            "source": "zerog",
            "vehicle_state": STATE_DRIVING,
            "driving": True,
            "location": {"latitude": 37.8000, "longitude": HOME[1]},
            "galaxy": {
                "system_summary": SYSTEM_SUMMARY_NORMAL,
                "navigation_status": {
                    "status": "guiding",
                    "destination": {"name": "Home", "latitude": HOME[0], "longitude": HOME[1]},
                    "instruction": {"remainingDurationSeconds": 180},
                },
            },
        }
    )
    assert eta_sensor.native_value == 3
    assert arriving_bin.is_on is True
    assert arriving_bin.extra_state_attributes is not None
    assert arriving_bin.extra_state_attributes["eta_minutes"] == 3
    assert attention_bin.is_on is False

    # Park with a brand-new completed route -> fires EventEntity + HA bus event exactly once
    new_drive_stats = {
        **DRIVE_STATS_RESPONSE,
        "lastDrive": {
            **DRIVE_STATS_RESPONSE["lastDrive"],
            "routeId": "00000043--newroute99",
            "distanceMeters": 15200,
            "durationSeconds": 900,
            "engagedSeconds": 810,
            "aolPercent": 96.0,
        },
    }
    coord.async_handle_zerog_push(
        {
            "schema_version": 1,
            "source": "zerog",
            "vehicle_state": STATE_PARKED,
            "driving": False,
            "location": {"latitude": HOME[0], "longitude": HOME[1]},
            "galaxy": {
                "system_summary": SYSTEM_SUMMARY_NORMAL,
                "drive_stats": new_drive_stats,
            },
        }
    )
    assert drive_ev_entity._last_event_type == "finished"
    assert drive_ev_entity._last_event_attributes is not None
    assert drive_ev_entity._last_event_attributes["distance_km"] == 15.2
    assert drive_ev_entity._last_event_attributes["engaged_percent"] == 90.0
    bus_events = [e for e in hass.bus.fired if e.event_type == EVENT_DRIVE_FINISHED]
    assert len(bus_events) == 1
    assert bus_events[0].data["device_name"] == "My Car"

    # Repeated parked heartbeat with same routeId does NOT re-fire
    coord.async_handle_zerog_push(
        {
            "schema_version": 1,
            "source": "zerog",
            "vehicle_state": STATE_PARKED,
            "driving": False,
            "galaxy": {
                "system_summary": SYSTEM_SUMMARY_NORMAL,
                "drive_stats": new_drive_stats,
            },
        }
    )
    assert len([e for e in hass.bus.fired if e.event_type == EVENT_DRIVE_FINISHED]) == 1

    # Needs attention exposes alerts list when active
    coord.data.health_alerts = ("overheating", "low_storage")
    assert attention_bin.is_on is True
    assert attention_bin.extra_state_attributes == {
        "alerts": ["overheating", "low_storage"],
        "alert_count": 2,
    }


async def test_drop_in_summary_card_js_asset_and_registration() -> None:
    """starpilot-card.js exists, registers custom:starpilot-card, and unregisters cleanly."""
    card_path = REPO_ROOT / "custom_components" / "starpilot" / "static" / "starpilot-card.js"
    text = card_path.read_text(encoding="utf-8")
    assert 'customElements.define("starpilot-card"' in text
    assert 'type: "starpilot-card"' in text
    assert "/starpilot-galaxy" in text

    hass = HomeAssistant()
    hass.data["frontend_themes"] = {}
    hass.data["lovelace"] = SimpleNamespace(dashboards={})
    entry = ConfigEntry(entry_id="card_1", unique_id="starpilot_Card111111111111")
    hass.config_entries.add(entry)
    hass.data[DOMAIN] = {
        "card_1": SimpleNamespace(entry=entry, data=StarPilotData(online=True))
    }

    await async_sync_frontend(hass)
    assert CARD_JS_EXTRA_URL in hass.data.get("extra_js_urls", set())

    hass.data[DOMAIN].clear()
    await async_sync_frontend(hass)
    assert CARD_JS_EXTRA_URL not in hass.data.get("extra_js_urls", set())


async def test_zeroconf_discovery_lite_flows_and_guards() -> None:
    """Passive mDNS discovery validates LAN IPv4, pre-fills ZeroG/Local, and blocks duplicates."""
    hass = HomeAssistant()

    # 1. Rejects non-private / loopback IPv4 cleanly
    bad_flow = StarPilotConfigFlow()
    bad_flow.hass = hass
    bad_flow.context = {}
    bad_res = await bad_flow.async_step_zeroconf(
        SimpleNamespace(ip_addresses=[IPv4Address("8.8.8.8")], port=8082)
    )
    assert bad_res["type"] == "abort"
    assert bad_res["reason"] == "cannot_connect"

    # 2. Unreachable LAN IP aborts cleanly
    unreach_flow = StarPilotConfigFlow()
    unreach_flow.hass = hass
    unreach_flow.context = {}
    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(side_effect=StarPilotConnectionError("offline")),
    ):
        res = await unreach_flow.async_step_zeroconf(
            SimpleNamespace(ip_addresses=[IPv4Address("192.168.1.42")], port=8082)
        )
    assert res["type"] == "abort"
    assert res["reason"] == "cannot_connect"

    # 3. Password-protected LAN comma still proceeds to zeroconf_confirm -> Local LAN prefilled
    pw_flow = StarPilotConfigFlow()
    pw_flow.hass = hass
    pw_flow.context = {}
    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(side_effect=StarPilotAuthError("password required")),
    ):
        confirm = await pw_flow.async_step_zeroconf(
            SimpleNamespace(ip_addresses=[IPv4Address("192.168.1.42")], port=8082)
        )
    assert confirm["type"] == "form"
    assert confirm["step_id"] == "zeroconf_confirm"
    local_form = await pw_flow.async_step_zeroconf_confirm({CONF_CONNECTION_MODE: CONN_LOCAL})
    assert local_form["step_id"] == "local"
    assert pw_flow._pending_data[CONF_HOST] == "192.168.1.42"
    assert pw_flow._pending_data[CONF_PORT] == 8082

    # 4. Discovered comma choosing ZeroG pre-fills LAN fallback + includes local Galaxy UI hint
    zg_flow = StarPilotConfigFlow()
    zg_flow.hass = hass
    zg_flow.context = {}
    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(
            return_value={"device_name": "Garage Civic", "unique_id": "starpilot_local_192_168_1_55"}
        ),
    ):
        confirm2 = await zg_flow.async_step_zeroconf(
            SimpleNamespace(ip_addresses=[IPv4Address("192.168.1.55")], port=8082)
        )
    assert confirm2["step_id"] == "zeroconf_confirm"
    assert confirm2["description_placeholders"]["name"] == "Garage Civic"
    assert confirm2["description_placeholders"]["host"] == "192.168.1.55"

    zg_form = await zg_flow.async_step_zeroconf_confirm({CONF_CONNECTION_MODE: CONN_ZEROG})
    assert zg_form["step_id"] == "zerog"
    assert zg_flow._pending_data[CONF_FALLBACK_MODE] == CONN_LOCAL
    assert zg_flow._pending_data[CONF_FALLBACK_HOST] == "192.168.1.55"
    assert "http://192.168.1.55:8082" in zg_form["description_placeholders"]["local_galaxy_hint"]

    # 5. Already-configured LAN IP aborts without showing duplicate discovery
    hass.config_entries.add(
        ConfigEntry(
            entry_id="existing_lan",
            unique_id="starpilot_existing_lan",
            data={CONF_CONNECTION_MODE: CONN_LOCAL, CONF_HOST: "192.168.1.55", CONF_PORT: 8082},
        )
    )
    dup_flow = StarPilotConfigFlow()
    dup_flow.hass = hass
    dup_flow.context = {}
    dup_res = await dup_flow.async_step_zeroconf(
        SimpleNamespace(ip_addresses=[IPv4Address("192.168.1.55")], port=8082)
    )
    assert dup_res["type"] == "abort"
    assert dup_res["reason"] == "already_configured"
