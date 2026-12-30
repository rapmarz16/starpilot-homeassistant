"""Tests for built-in StarPilot Galaxy theme and auto-wired sidebar dashboard."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_THEMES_UPDATED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.starpilot.const import (
    CONF_SHOW_SIDEBAR_DASHBOARD,
    DOMAIN,
)
from custom_components.starpilot.coordinator import StarPilotData
from custom_components.starpilot.frontend import (
    DASHBOARD_URL_PATH,
    STARPILOT_GALAXY_THEME,
    THEME_NAME,
    async_rebuild_dashboard,
    async_sync_frontend,
)


def _setup_mock_car(
    hass: HomeAssistant,
    *,
    entry_id: str,
    unique_id: str,
    car_name: str,
    prefix: str,
    show_dashboard: bool = True,
) -> ConfigEntry:
    entry = ConfigEntry(
        entry_id=entry_id,
        unique_id=unique_id,
        title=car_name,
        options={CONF_SHOW_SIDEBAR_DASHBOARD: show_dashboard},
    )
    hass.config_entries.add(entry)
    coord = SimpleNamespace(
        entry=entry,
        data=StarPilotData(online=True, device_name=car_name),
    )
    hass.data.setdefault(DOMAIN, {})[entry_id] = coord

    ent_reg = er.async_get(hass)
    samples = [
        (f"binary_sensor.{prefix}_online", "binary_online", None),
        (
            f"binary_sensor.{prefix}_cached_parked_snapshot_available",
            "binary_parked_snapshot_available",
            None,
        ),
        (f"sensor.{prefix}_vehicle_state", "sensor_vehicle_state", None),
        (f"sensor.{prefix}_car_battery_voltage", "sensor_battery_voltage", None),
        (f"sensor.{prefix}_updater_status", "sensor_updater_status", None),
        (f"sensor.{prefix}_latest_sentry_event", "sensor_latest_sentry_event", None),
        (f"update.{prefix}_starpilot_software", "update_software", None),
        (f"button.{prefix}_check_updates", "button_check_updates", None),
        (f"device_tracker.{prefix}_location", "location", None),
        (f"text.{prefix}_send_destination", "text_send_destination", None),
        (f"image.{prefix}_latest_sentry_photo", "latest_sentry_photo", None),
        (f"camera.{prefix}_wide_snapshot", "camera_wide_snapshot", None),
        (f"sensor.{prefix}_hotspot_temp", "sensor_hotspot_temp", "integration"),
    ]
    for entity_id, suffix, disabled_by in samples:
        ent_reg.register(
            entity_id,
            f"{unique_id}_{suffix}",
            entry_id,
            disabled_by=disabled_by,
        )
    return entry


async def test_auto_theme_registration_reload_survival_and_cleanup() -> None:
    """StarPilot Galaxy theme auto-registers, survives reloads, respects user overrides, and cleans up."""
    hass = HomeAssistant()
    hass.data["frontend_themes"] = {}
    hass.data["lovelace"] = SimpleNamespace(dashboards={})
    _setup_mock_car(
        hass,
        entry_id="e1",
        unique_id="starpilot_Car1111111111111",
        car_name="My Sedan",
        prefix="my_sedan",
    )

    await async_sync_frontend(hass)
    assert THEME_NAME in hass.data["frontend_themes"]
    assert hass.data["frontend_themes"][THEME_NAME]["primary-color"] == "#9d72ff"
    assert set(hass.data["frontend_themes"][THEME_NAME]["modes"].keys()) == {
        "dark",
        "light",
    }

    # Simulate frontend.reload_themes clearing themes -> listener re-injects StarPilot Galaxy
    hass.data["frontend_themes"].clear()
    hass.bus.async_fire(EVENT_THEMES_UPDATED)
    assert THEME_NAME in hass.data["frontend_themes"]

    # L3: User custom override with the same name relinquishes ownership so unload preserves it
    hass.data["frontend_themes"][THEME_NAME] = {"primary-color": "#123456"}
    hass.bus.async_fire(EVENT_THEMES_UPDATED)
    assert hass.data["frontend_themes"][THEME_NAME]["primary-color"] == "#123456"

    hass.data[DOMAIN].clear()
    await async_sync_frontend(hass)
    assert hass.data["frontend_themes"][THEME_NAME]["primary-color"] == "#123456"
    assert DASHBOARD_URL_PATH not in hass.data["lovelace"].dashboards
    assert DASHBOARD_URL_PATH not in hass.data.get("frontend_panels", {})


async def test_auto_wired_dashboard_resolves_real_entities_and_multi_car_tabs() -> None:
    """Editable Storage Dashboard seeds cleanly for multi-car, escapes remote names, and guards rebuild."""
    hass = HomeAssistant()
    hass.data["frontend_themes"] = {}
    hass.data["lovelace"] = SimpleNamespace(dashboards={})

    # H3: Multi-car startup defers first-time seed until all enabled entries finish loading
    entry2_pending = ConfigEntry(
        entry_id="e2",
        unique_id="starpilot_Car2222222222222",
        title="Civic Touring",
        options={CONF_SHOW_SIDEBAR_DASHBOARD: True},
    )
    hass.config_entries.add(entry2_pending)
    _setup_mock_car(
        hass,
        entry_id="e1",
        unique_id="starpilot_Car1111111111111",
        car_name="My Sedan {{ evil }} <img src=x>",
        prefix="my_sedan",
    )
    await async_sync_frontend(hass)
    assert DASHBOARD_URL_PATH not in hass.data["lovelace"].dashboards  # deferred for Car 2!

    _setup_mock_car(
        hass,
        entry_id="e2",
        unique_id="starpilot_Car2222222222222",
        car_name="Civic Touring",
        prefix="civic_touring",
    )
    await async_sync_frontend(hass)
    assert DASHBOARD_URL_PATH in hass.data["frontend_panels"]
    assert hass.data["frontend_panels"][DASHBOARD_URL_PATH]["sidebar_icon"] == "starpilot:logo"
    assert hass.data["frontend_panels"][DASHBOARD_URL_PATH]["config"] == {"mode": "storage"}
    assert any("starpilot-icons.js" in u for u in hass.data.get("extra_js_urls", set()))
    dashboard = hass.data["lovelace"].dashboards[DASHBOARD_URL_PATH]
    assert dashboard.mode == "storage"

    cfg = await dashboard.async_load(False)
    info = await dashboard.async_get_info()
    assert info["views"] == 2
    assert len(cfg["views"]) == 2
    assert cfg["views"][1]["title"] == "Civic Touring"
    assert cfg["views"][1]["path"] == "civic-touring"
    # Full-width top banner aligns all 3 columns cleanly underneath
    assert cfg["views"][0]["sections"][0]["column_span"] == 3

    # H4: Remote device_name is wrapped in {% raw %} and stripped of HTML angle brackets
    hero_md = cfg["views"][0]["sections"][0]["cards"][0]["content"]
    assert "{% raw %}My Sedan {{ evil }} img src=x{% endraw %}" in hero_md

    serialized = json.dumps(cfg)
    assert "binary_sensor.my_sedan_online" in serialized
    assert "sensor.my_sedan_updater_status" in serialized
    assert "update.my_sedan_starpilot_software" in serialized
    assert "binary_sensor.civic_touring_online" in serialized
    assert "starpilot_online" not in serialized
    assert "camera_view" not in serialized
    assert "hotspot_temp" not in serialized  # disabled entity skipped cleanly
    assert "Navigate Home" in serialized
    assert "starpilot.send_destination" in serialized
    assert "zone.home" in serialized
    assert "text.my_sedan_send_destination" in serialized

    # H10 & L1: Photo cards are conditionally hidden, use 'name' (not 'title'), and snapshot gates on binary sensor
    sentry_cards = cfg["views"][0]["sections"][-1]["cards"]
    cond_cards = [c for c in sentry_cards if c["type"] == "conditional"]
    assert len(cond_cards) == 2
    for cond in cond_cards:
        assert "name" in cond["card"]
        assert "title" not in cond["card"]
    assert cond_cards[1]["conditions"] == [
        {
            "condition": "state",
            "entity": "binary_sensor.my_sedan_cached_parked_snapshot_available",
            "state": "on",
        }
    ]

    # User customizes their dashboard via HA UI -> edits MUST survive updates / reloads!
    user_custom = {"title": "My Custom StarPilot", "views": [{"title": "Custom Tab"}]}
    await dashboard.async_save(user_custom)

    # Simulate restart / HACS update (dashboards dict cleared, storage persists)
    hass.data["lovelace"].dashboards.clear()
    await async_sync_frontend(hass)
    reloaded_dash = hass.data["lovelace"].dashboards[DASHBOARD_URL_PATH]
    assert await reloaded_dash.async_load(False) == user_custom

    # Explicit rebuild regenerates from current cars
    await async_rebuild_dashboard(hass)
    rebuilt = await hass.data["lovelace"].dashboards[DASHBOARD_URL_PATH].async_load(False)
    assert rebuilt["title"] == "StarPilot"
    assert len(rebuilt["views"]) == 2

    # H3: Disabling show_sidebar_dashboard removes panel, and rebuild refuses empty wipe
    for coord in hass.data[DOMAIN].values():
        coord.entry.options[CONF_SHOW_SIDEBAR_DASHBOARD] = False
    await async_sync_frontend(hass)
    assert DASHBOARD_URL_PATH not in hass.data["lovelace"].dashboards
    assert DASHBOARD_URL_PATH not in hass.data["frontend_panels"]
    with pytest.raises(HomeAssistantError, match="sidebar dashboard enabled"):
        await async_rebuild_dashboard(hass)
    # Built-in theme stays available for users' custom dashboards
    assert THEME_NAME in hass.data["frontend_themes"]
    assert STARPILOT_GALAXY_THEME["accent-color"] == "#4de8e8"
