"""Tests for StarPilot services, lifecycle, manifests, hassfest string rules, and YAML assets."""

from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import yaml

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr

from custom_components.starpilot import async_setup_entry, async_unload_entry
from custom_components.starpilot.const import (
    CONF_CONNECTION_MODE,
    CONF_FIRESTAR_URL,
    CONF_PASSWORD,
    CONN_FIRESTAR,
    DOMAIN,
    SERVICE_CAPTURE_SNAPSHOT,
    SERVICE_CHECK_UPDATES,
    SERVICE_CLEAR_DESTINATION,
    SERVICE_REBUILD_DASHBOARD,
    SERVICE_REFRESH,
    SERVICE_SEND_DESTINATION,
)
from custom_components.starpilot.coordinator import StarPilotData
from custom_components.starpilot.services import (
    async_register_services,
    async_unregister_services,
)

from .fixtures import FIRESTAR_URL

REPO_ROOT = Path(__file__).resolve().parent.parent


def _mock_coord(name: str) -> SimpleNamespace:
    wide_cam = SimpleNamespace(async_capture_snapshot=AsyncMock(return_value=b"\xff\xd8\xff"))
    return SimpleNamespace(
        data=SimpleNamespace(device_name=name),
        cameras={"wide": wide_cam},
        client=SimpleNamespace(
            async_set_navigation_destination=AsyncMock(return_value={}),
            async_clear_navigation_destination=AsyncMock(return_value={}),
            async_software_action=AsyncMock(return_value={}),
        ),
        async_request_full_refresh=AsyncMock(),
        async_refresh_navigation=AsyncMock(),
        async_refresh_software=AsyncMock(),
        schedule_software_followup_refreshes=lambda *args, **kwargs: None,
    )


async def test_services_require_device_id_when_multiple_cars_configured() -> None:
    """Multi-car setups require explicit device_id; actions trigger targeted refreshes."""
    hass = HomeAssistant()
    c1 = _mock_coord("Car 1")
    c2 = _mock_coord("Car 2")
    hass.data[DOMAIN] = {"entry_1": c1, "entry_2": c2}
    dr.async_get(hass).register("dev_1", "entry_1")
    dr.async_get(hass).register("dev_2", "entry_2")

    async_register_services(hass)

    # Omitting device_id with >1 car must fail rather than broadcasting to all cars
    with pytest.raises(ServiceValidationError, match="Multiple StarPilot devices"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_DESTINATION,
            {"name": "Airport", "latitude": 37.6213, "longitude": -122.379},
        )

    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_DESTINATION,
        {
            "device_id": "dev_1",
            "name": "Airport",
            "latitude": 37.6213,
            "longitude": -122.379,
            "address": "SFO",
        },
    )
    c1.client.async_set_navigation_destination.assert_awaited_once()
    c1.async_refresh_navigation.assert_awaited_once()
    c1.async_request_full_refresh.assert_not_awaited()

    # Zone-based destination resolves coordinates & friendly_name from HA zone
    hass.states.async_set(
        "zone.home",
        "zoning",
        {"friendly_name": "Home", "latitude": 43.6532, "longitude": -79.3832},
    )
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_DESTINATION,
        {"device_id": "dev_1", "zone": "zone.home"},
    )
    c1.client.async_set_navigation_destination.assert_awaited_with(
        name="Home", latitude=43.6532, longitude=-79.3832, address=None
    )

    with pytest.raises(ServiceValidationError, match="zone, a search query, or name"):
        await hass.services.async_call(
            DOMAIN, SERVICE_SEND_DESTINATION, {"device_id": "dev_1"}
        )

    await hass.services.async_call(
        DOMAIN, SERVICE_CAPTURE_SNAPSHOT, {"device_id": "dev_1", "camera": "wide"}
    )
    c1.cameras["wide"].async_capture_snapshot.assert_awaited_once()

    async_unregister_services(hass)
    assert not hass.services.has_service(DOMAIN, SERVICE_CAPTURE_SNAPSHOT)


async def test_integration_setup_and_unload_closes_isolated_session() -> None:
    """Setup creates an isolated DummyCookieJar session and unload closes it."""
    hass = HomeAssistant()
    entry = ConfigEntry(
        entry_id="lifecycle_1",
        data={
            CONF_CONNECTION_MODE: CONN_FIRESTAR,
            CONF_FIRESTAR_URL: FIRESTAR_URL,
            CONF_PASSWORD: "secret",
        },
    )

    with patch(
        "custom_components.starpilot.coordinator.StarPilotDataUpdateCoordinator._async_update_data",
        new=AsyncMock(return_value=StarPilotData(online=True, device_name="My Civic")),
    ):
        assert await async_setup_entry(hass, entry) is True

    coord = hass.data[DOMAIN][entry.entry_id]
    session = coord.client._session
    assert session.closed is False

    assert await async_unload_entry(hass, entry) is True
    assert session.closed is True
    assert entry.entry_id not in hass.data[DOMAIN]


def _walk_strings(obj: object) -> list[str]:
    if isinstance(obj, str):
        return [obj]
    if isinstance(obj, dict):
        out: list[str] = []
        for val in obj.values():
            out.extend(_walk_strings(val))
        return out
    if isinstance(obj, list):
        out = []
        for item in obj:
            out.extend(_walk_strings(item))
        return out
    return []


def test_manifests_hassfest_strings_blueprints_and_dashboard_valid() -> None:
    """Validate manifest, hassfest translation rules (no HTML tags or literal URLs), and YAML."""
    manifest = json.loads(
        (REPO_ROOT / "custom_components" / "starpilot" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["domain"] == "starpilot"
    assert manifest["config_flow"] is True
    assert manifest["integration_type"] == "device"
    assert "zeroconf" not in manifest

    # Verify manifest keys after domain/name are alphabetically sorted (hassfest requirement)
    keys = list(manifest.keys())
    assert keys[:2] == ["domain", "name"]
    assert keys[2:] == sorted(keys[2:])

    strings = json.loads(
        (REPO_ROOT / "custom_components" / "starpilot" / "strings.json").read_text(encoding="utf-8")
    )
    en = json.loads(
        (REPO_ROOT / "custom_components" / "starpilot" / "translations" / "en.json").read_text(
            encoding="utf-8"
        )
    )
    assert strings == en

    # Hassfest forbids HTML tags (<...>) and literal http(s):// URLs in strings.json!
    for text in _walk_strings(strings):
        assert not re.search(r"<[^>]+>", text), f"Forbidden HTML-like tag in translation: {text}"
        assert "http://" not in text and "https://" not in text, (
            f"Forbidden literal URL in translation: {text}"
        )

    services = yaml.safe_load(
        (REPO_ROOT / "custom_components" / "starpilot" / "services.yaml").read_text(encoding="utf-8")
    )
    assert set(services.keys()) == {
        SERVICE_SEND_DESTINATION,
        SERVICE_CLEAR_DESTINATION,
        SERVICE_CHECK_UPDATES,
        SERVICE_REFRESH,
        SERVICE_CAPTURE_SNAPSHOT,
        SERVICE_REBUILD_DASHBOARD,
    }

    class _HABlueprintLoader(yaml.SafeLoader):
        pass

    _HABlueprintLoader.add_constructor(
        "!input", lambda loader, node: f"!input {loader.construct_scalar(node)}"
    )

    blueprint_dir = REPO_ROOT / "blueprints" / "automation" / "starpilot"
    for bp_path in sorted(blueprint_dir.glob("*.yaml")):
        parsed = yaml.load(bp_path.read_text(encoding="utf-8"), Loader=_HABlueprintLoader)
        assert parsed["blueprint"]["domain"] == "automation"

    # Sentry blueprint uses image: entity_picture (compatible with HA image.* entities)
    sentry_bp = (blueprint_dir / "sentry_alarm_alert.yaml").read_text(encoding="utf-8")
    assert "entity_picture" in sentry_bp

    # Dashboard does NOT use camera_view: auto (prevents waking parked camera every 10s)
    dashboard_text = (REPO_ROOT / "dashboards" / "starpilot_dashboard.yaml").read_text(
        encoding="utf-8"
    )
    assert "camera_view: auto" not in dashboard_text
    dashboard = yaml.safe_load(dashboard_text)
    assert dashboard["title"] == "StarPilot"
    assert dashboard["views"][0]["type"] == "sections"
    assert dashboard["views"][0]["theme"] == "StarPilot Galaxy"
    assert "sensor.starpilot_updater_status" in dashboard_text

    # Companion StarPilot Galaxy theme parses cleanly and includes dark & light modes
    theme = yaml.safe_load(
        (REPO_ROOT / "themes" / "starpilot_galaxy.yaml").read_text(encoding="utf-8")
    )
    assert "StarPilot Galaxy" in theme
    assert set(theme["StarPilot Galaxy"]["modes"].keys()) == {"dark", "light"}
