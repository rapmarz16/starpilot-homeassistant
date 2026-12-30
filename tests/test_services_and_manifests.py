"""Tests for StarPilot services, manifests, translations, blueprints, and dashboard YAML."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import yaml

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import device_registry as dr

from custom_components.starpilot.const import (
    DOMAIN,
    SERVICE_CHECK_UPDATES,
    SERVICE_CLEAR_DESTINATION,
    SERVICE_REFRESH,
    SERVICE_SEND_DESTINATION,
)
from custom_components.starpilot.services import (
    async_register_services,
    async_unregister_services,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _mock_coord(name: str) -> SimpleNamespace:
    return SimpleNamespace(
        data=SimpleNamespace(device_name=name),
        client=SimpleNamespace(
            async_set_navigation_destination=AsyncMock(return_value={}),
            async_clear_navigation_destination=AsyncMock(return_value={}),
            async_software_action=AsyncMock(return_value={}),
        ),
        async_request_full_refresh=AsyncMock(),
    )


async def test_services_single_and_multi_device_targeting() -> None:
    """Services target either a specific device_id or all configured StarPilot devices."""
    hass = HomeAssistant()
    c1 = _mock_coord("Car 1")
    c2 = _mock_coord("Car 2")
    hass.data[DOMAIN] = {"entry_1": c1, "entry_2": c2}
    dr.async_get(hass).register("dev_1", "entry_1")
    dr.async_get(hass).register("dev_2", "entry_2")

    async_register_services(hass)

    # Target Car 1 specifically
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
    c1.client.async_set_navigation_destination.assert_awaited_once_with(
        name="Airport", latitude=37.6213, longitude=-122.379, address="SFO"
    )
    c2.client.async_set_navigation_destination.assert_not_awaited()

    # Broadcast clear/check/refresh to all configured devices when device_id omitted
    await hass.services.async_call(DOMAIN, SERVICE_CLEAR_DESTINATION, {})
    assert c1.client.async_clear_navigation_destination.await_count == 1
    assert c2.client.async_clear_navigation_destination.await_count == 1

    await hass.services.async_call(DOMAIN, SERVICE_CHECK_UPDATES, {})
    c1.client.async_software_action.assert_awaited_once_with("check")
    c2.client.async_software_action.assert_awaited_once_with("check")

    await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {"device_id": "dev_2"})
    assert c2.async_request_full_refresh.await_count == 3

    # Unknown device_id raises validation error
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(DOMAIN, SERVICE_REFRESH, {"device_id": "nonexistent"})

    async_unregister_services(hass)
    assert not hass.services.has_service(DOMAIN, SERVICE_SEND_DESTINATION)


async def test_integration_setup_and_unload_lifecycle() -> None:
    """Verify async_setup_entry sets up coordinator/services and async_unload_entry cleans up."""
    from unittest.mock import patch

    from homeassistant.config_entries import ConfigEntry

    from custom_components.starpilot import async_setup_entry, async_unload_entry
    from custom_components.starpilot.const import (
        CONF_CONNECTION_MODE,
        CONF_FIRESTAR_URL,
        CONF_PASSWORD,
        CONN_FIRESTAR,
    )
    from custom_components.starpilot.coordinator import StarPilotData

    from .fixtures import FIRESTAR_URL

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

    assert entry.entry_id in hass.data[DOMAIN]
    assert hass.services.has_service(DOMAIN, SERVICE_SEND_DESTINATION)

    assert await async_unload_entry(hass, entry) is True
    assert entry.entry_id not in hass.data[DOMAIN]
    assert not hass.services.has_service(DOMAIN, SERVICE_SEND_DESTINATION)


def test_manifests_translations_blueprints_and_dashboard_valid() -> None:
    """Validate JSON/YAML structure of HACS manifest, HA strings, services, blueprints, and dashboard."""
    manifest = json.loads(
        (REPO_ROOT / "custom_components" / "starpilot" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest["domain"] == "starpilot"
    assert manifest["config_flow"] is True
    assert manifest["version"]

    hacs = json.loads((REPO_ROOT / "hacs.json").read_text(encoding="utf-8"))
    assert hacs["name"] == "StarPilot"

    strings = json.loads(
        (REPO_ROOT / "custom_components" / "starpilot" / "strings.json").read_text(encoding="utf-8")
    )
    en = json.loads(
        (REPO_ROOT / "custom_components" / "starpilot" / "translations" / "en.json").read_text(
            encoding="utf-8"
        )
    )
    assert strings == en

    services = yaml.safe_load(
        (REPO_ROOT / "custom_components" / "starpilot" / "services.yaml").read_text(encoding="utf-8")
    )
    assert set(services.keys()) == {
        SERVICE_SEND_DESTINATION,
        SERVICE_CLEAR_DESTINATION,
        SERVICE_CHECK_UPDATES,
        SERVICE_REFRESH,
    }

    # Custom YAML loader supporting Home Assistant !input tag for blueprints
    class _HABlueprintLoader(yaml.SafeLoader):
        pass

    _HABlueprintLoader.add_constructor(
        "!input", lambda loader, node: f"!input {loader.construct_scalar(node)}"
    )

    blueprint_dir = REPO_ROOT / "blueprints" / "automation" / "starpilot"
    blueprints = sorted(blueprint_dir.glob("*.yaml"))
    assert len(blueprints) == 4
    for bp_path in blueprints:
        parsed = yaml.load(bp_path.read_text(encoding="utf-8"), Loader=_HABlueprintLoader)
        assert parsed["blueprint"]["domain"] == "automation"
        assert "trigger" in parsed and "action" in parsed

    dashboard = yaml.safe_load(
        (REPO_ROOT / "dashboards" / "starpilot_dashboard.yaml").read_text(encoding="utf-8")
    )
    assert dashboard["title"] == "StarPilot"
    assert len(dashboard["views"]) >= 1
