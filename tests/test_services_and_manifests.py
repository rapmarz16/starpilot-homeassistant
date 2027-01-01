"""Tests for StarPilot services, lifecycle, manifests, hassfest string rules, and YAML assets."""

from __future__ import annotations

import json
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
import yaml

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr, entity_registry as er

from custom_components.starpilot import async_setup_entry, async_unload_entry
from custom_components.starpilot.api import GalaxyEndpoint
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
from custom_components.starpilot.diagnostics import async_get_config_entry_diagnostics
from custom_components.starpilot.services import (
    async_register_services,
    async_unregister_services,
)

from .fixtures import FIRESTAR_URL, VALID_SLUG

REPO_ROOT = Path(__file__).resolve().parent.parent


def _mock_coord(name: str, entry_id: str = "entry_1") -> SimpleNamespace:
    wide_cam = SimpleNamespace(
        unique_id=f"{entry_id}_camera_wide_snapshot",
        async_capture_snapshot=AsyncMock(return_value=b"\xff\xd8\xff"),
    )
    narrow_cam = SimpleNamespace(
        unique_id=f"{entry_id}_camera_narrow_snapshot",
        async_capture_snapshot=AsyncMock(return_value=b"\xff\xd8\xff"),
    )
    client = SimpleNamespace(
        endpoints=[GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
        active_endpoint=GalaxyEndpoint.from_firestar(FIRESTAR_URL),
        async_set_navigation_destination=AsyncMock(return_value={}),
        async_clear_navigation_destination=AsyncMock(return_value={}),
        async_software_action=AsyncMock(return_value={}),
    )
    coord = SimpleNamespace(
        entry=ConfigEntry(entry_id=entry_id, unique_id=entry_id, title=name),
        data=SimpleNamespace(device_name=name),
        cameras={"wide": wide_cam, "narrow": narrow_cam},
        client=client,
        async_request_full_refresh=AsyncMock(),
        async_refresh_navigation=AsyncMock(),
        async_refresh_software=AsyncMock(),
        schedule_software_followup_refreshes=lambda *args, **kwargs: None,
    )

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

    async def _sw_action(action: str, *, branch: str | None = None) -> None:
        if branch is not None:
            await client.async_software_action(action, branch=branch)
        else:
            await client.async_software_action(action)
        await coord.async_refresh_software()
        coord.schedule_software_followup_refreshes()

    coord.async_set_navigation_destination = _set_nav
    coord.async_clear_navigation_destination = _clear_nav
    coord.async_software_action = _sw_action
    return coord


async def test_services_require_device_id_when_multiple_cars_configured() -> None:
    """Multi-car setups require explicit device_id; validates all 6 services, admin guard, and inputs."""
    hass = HomeAssistant()
    c1 = _mock_coord("Car 1", "entry_1")
    c2 = _mock_coord("Car 2", "entry_2")
    hass.data[DOMAIN] = {"entry_1": c1, "entry_2": c2}
    dr.async_get(hass).register("dev_1", "entry_1")
    dr.async_get(hass).register("dev_2", "entry_2")
    er.async_get(hass).register(
        "camera.car_1_narrow",
        "entry_1_camera_narrow_snapshot",
        "entry_1",
        disabled_by="integration",
    )

    async_register_services(hass)

    # H3: rebuild_dashboard is registered as an admin-only service
    assert (DOMAIN, SERVICE_REBUILD_DASHBOARD) in hass.services.admin_services

    # Omitting device_id with >1 car must fail rather than broadcasting to all cars
    with pytest.raises(ServiceValidationError, match="Multiple StarPilot devices"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_DESTINATION,
            {"name": "Airport", "latitude": 37.6213, "longitude": -122.379},
        )

    # H8: Non-zone entities and conflicting destination sources are rejected
    with pytest.raises(vol.Invalid):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_DESTINATION,
            {"device_id": "dev_1", "zone": "person.alice"},
        )
    with pytest.raises(ServiceValidationError, match="only one destination source"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_DESTINATION,
            {"device_id": "dev_1", "zone": "zone.home", "query": "City Hall"},
        )
    # L7: Whitespace-only name is rejected
    with pytest.raises(ServiceValidationError, match="zone, a search query, or name"):
        await hass.services.async_call(
            DOMAIN,
            SERVICE_SEND_DESTINATION,
            {"device_id": "dev_1", "name": "   ", "latitude": 37.6, "longitude": -122.3},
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
        {"friendly_name": "Home", "latitude": 39.7817, "longitude": -89.6501},
    )
    await hass.services.async_call(
        DOMAIN,
        SERVICE_SEND_DESTINATION,
        {"device_id": "dev_1", "zone": "zone.home"},
    )
    c1.client.async_set_navigation_destination.assert_awaited_with(
        name="Home", latitude=39.7817, longitude=-89.6501, address=None
    )

    # Test clear_destination, check_updates, refresh services
    await hass.services.async_call(DOMAIN, SERVICE_CLEAR_DESTINATION, {"device_id": "dev_1"})
    c1.client.async_clear_navigation_destination.assert_awaited_once()
    await hass.services.async_call(DOMAIN, SERVICE_CHECK_UPDATES, {"device_id": "dev_1"})
    c1.client.async_software_action.assert_awaited_once_with("check")
    c1.async_refresh_software.assert_awaited_once()
    await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {"device_id": "dev_1"})
    c1.async_request_full_refresh.assert_awaited_once()

    # Enabled wide camera captures; disabled narrow camera is rejected (M6)
    await hass.services.async_call(
        DOMAIN, SERVICE_CAPTURE_SNAPSHOT, {"device_id": "dev_1", "camera": "wide"}
    )
    c1.cameras["wide"].async_capture_snapshot.assert_awaited_once()
    with pytest.raises(HomeAssistantError, match="disabled"):
        await hass.services.async_call(
            DOMAIN, SERVICE_CAPTURE_SNAPSHOT, {"device_id": "dev_1", "camera": "narrow"}
        )

    async_unregister_services(hass)
    assert not hass.services.has_service(DOMAIN, SERVICE_CAPTURE_SNAPSHOT)


async def test_diagnostics_redacts_secrets_and_coordinates() -> None:
    """Diagnostics output redacts passwords, Firestar slugs/URLs, and GPS coordinates."""
    hass = HomeAssistant()
    entry = ConfigEntry(
        entry_id="diag_1",
        unique_id=f"starpilot_{VALID_SLUG}",
        data={
            CONF_CONNECTION_MODE: CONN_FIRESTAR,
            CONF_FIRESTAR_URL: FIRESTAR_URL,
            CONF_PASSWORD: "super-secret-password",
        },
    )
    entry.runtime_data = SimpleNamespace(
        client=SimpleNamespace(
            endpoints=[GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
            active_endpoint=GalaxyEndpoint.from_firestar(FIRESTAR_URL),
        ),
        update_interval=None,
        voltage_is_fresh=True,
        data=StarPilotData(
            online=True,
            device_name="My Civic",
            galaxy_status={"url": FIRESTAR_URL},
            navigation_status={
                "location": {"latitude": 39.7817, "longitude": -89.6501},
                "destination": {"name": "Home", "address": "123 Secret St"},
            },
        ),
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    serialized = json.dumps(diag)
    assert "super-secret-password" not in serialized
    assert VALID_SLUG not in serialized
    assert "39.7817" not in serialized
    assert "123 Secret St" not in serialized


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

    # M5: Setup failure during platform forwarding closes isolated session & cleans hass.data
    fail_entry = ConfigEntry(
        entry_id="lifecycle_fail",
        data={
            CONF_CONNECTION_MODE: CONN_FIRESTAR,
            CONF_FIRESTAR_URL: FIRESTAR_URL,
            CONF_PASSWORD: "secret",
        },
    )
    created_sessions: list[object] = []
    orig_create = __import__("custom_components.starpilot", fromlist=["create_isolated_session"]).create_isolated_session

    def _track_session(h: HomeAssistant):
        s = orig_create(h)
        created_sessions.append(s)
        return s

    with (
        patch("custom_components.starpilot.create_isolated_session", side_effect=_track_session),
        patch(
            "custom_components.starpilot.coordinator.StarPilotDataUpdateCoordinator._async_update_data",
            new=AsyncMock(return_value=StarPilotData(online=True, device_name="My Civic")),
        ),
        patch.object(
            hass.config_entries,
            "async_forward_entry_setups",
            new=AsyncMock(side_effect=RuntimeError("platform boom")),
        ),
        pytest.raises(RuntimeError, match="platform boom"),
    ):
        await async_setup_entry(hass, fail_entry)

    assert created_sessions and created_sessions[0].closed is True  # type: ignore[attr-defined]
    assert fail_entry.entry_id not in hass.data.get(DOMAIN, {})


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
    assert manifest["zeroconf"] == ["_sp-galaxy._tcp.local."]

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
        (REPO_ROOT / "examples" / "themes" / "starpilot_galaxy.yaml").read_text(
            encoding="utf-8"
        )
    )
    assert "StarPilot Galaxy" in theme
    assert set(theme["StarPilot Galaxy"]["modes"].keys()) == {"dark", "light"}
