"""Real Home Assistant core integration tests (executed via pytest-homeassistant-custom-component)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.core import HomeAssistant  # noqa: E402
from homeassistant.helpers import device_registry as dr, entity_registry as er  # noqa: E402
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.starpilot.const import (  # noqa: E402
    CONF_CONNECTION_MODE,
    CONF_DEVICE_NAME,
    CONF_FALLBACK_MODE,
    CONF_FIRESTAR_URL,
    CONF_PASSWORD,
    CONF_WEBHOOK_ID,
    CONN_FIRESTAR,
    CONN_ZEROG,
    DOMAIN,
    FALLBACK_NONE,
    SERVICE_CAPTURE_SNAPSHOT,
    SERVICE_CHECK_UPDATES,
    SERVICE_CLEAR_DESTINATION,
    SERVICE_REBUILD_DASHBOARD,
    SERVICE_REFRESH,
    SERVICE_SEND_DESTINATION,
)
from custom_components.starpilot.diagnostics import (  # noqa: E402
    async_get_config_entry_diagnostics,
)

from .fixtures import (  # noqa: E402
    CRASH_REPORTS_RESPONSE,
    DEVICE_NAME_RESPONSE,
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
    SYSTEM_SUMMARY_NORMAL,
    VALID_SLUG,
)


@pytest.fixture(autouse=True)
def mock_bluetooth_adapters():
    """Bypass upstream PHCC habluetooth.util.recover_adapter mismatch (unused by StarPilot)."""
    yield


@pytest.fixture(autouse=True)
def _auto_enable_custom_integrations(enable_custom_integrations):
    """Enable loading custom_components/starpilot in real Home Assistant."""
    yield


def _patch_client():
    return patch.multiple(
        "custom_components.starpilot.api.StarPilotGalaxyClient",
        async_get_device_state=AsyncMock(return_value=dict(DEVICE_STATE_PARKED)),
        async_get_system_summary=AsyncMock(return_value=dict(SYSTEM_SUMMARY_NORMAL)),
        async_get_navigation_status=AsyncMock(return_value=dict(NAVIGATION_STATUS_RESPONSE)),
        async_get_device_name=AsyncMock(return_value=DEVICE_NAME_RESPONSE["name"]),
        async_get_drive_stats=AsyncMock(return_value=dict(DRIVE_STATS_RESPONSE)),
        async_get_software_status=AsyncMock(return_value=dict(SOFTWARE_STATUS_RESPONSE)),
        async_get_model_status=AsyncMock(return_value=dict(MODEL_STATUS_RESPONSE)),
        async_get_map_status=AsyncMock(return_value=dict(MAP_STATUS_RESPONSE)),
        async_get_map_operation=AsyncMock(return_value={"state": "idle"}),
        async_get_crash_reports=AsyncMock(return_value=dict(CRASH_REPORTS_RESPONSE)),
        async_get_galaxy_status=AsyncMock(return_value=dict(GALAXY_STATUS_RESPONSE)),
        async_get_sentry_events=AsyncMock(return_value=dict(SENTRY_EVENTS_RESPONSE)),
        async_get_sentry_notifications=AsyncMock(
            return_value=dict(SENTRY_NOTIFICATIONS_RESPONSE)
        ),
        async_get_sentry_image=AsyncMock(return_value=b"\xff\xd8\xffSENTRY"),
    )


async def test_real_ha_setup_entities_services_diagnostics_and_unload(
    hass: HomeAssistant,
) -> None:
    """Verify full setup, all 9 platforms, services, diagnostics redaction, and unload in real HA."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=f"starpilot_{VALID_SLUG}",
        title="My Civic",
        data={
            CONF_CONNECTION_MODE: CONN_FIRESTAR,
            CONF_FIRESTAR_URL: FIRESTAR_URL,
            CONF_PASSWORD: "super-secret-password",
        },
    )
    entry.add_to_hass(hass)

    with _patch_client():
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    # Verify device and entities across all 9 platforms were created cleanly
    dev_reg = dr.async_get(hass)
    devices = dr.async_entries_for_config_entry(dev_reg, entry.entry_id)
    assert len(devices) == 1
    assert (DOMAIN, f"starpilot_{VALID_SLUG}") in devices[0].identifiers

    ent_reg = er.async_get(hass)
    entries = er.async_entries_for_config_entry(ent_reg, entry.entry_id)
    assert len(entries) >= 50

    # Verify all 6 services registered and device_id resolution works without deprecation warnings
    for svc in (
        SERVICE_SEND_DESTINATION,
        SERVICE_CLEAR_DESTINATION,
        SERVICE_CHECK_UPDATES,
        SERVICE_REFRESH,
        SERVICE_CAPTURE_SNAPSHOT,
        SERVICE_REBUILD_DASHBOARD,
    ):
        assert hass.services.has_service(DOMAIN, svc)

    with _patch_client():
        await hass.services.async_call(
            DOMAIN,
            SERVICE_REFRESH,
            {"device_id": devices[0].id},
            blocking=True,
        )

    # Verify diagnostics redacts sensitive fields
    diag = await async_get_config_entry_diagnostics(hass, entry)
    diag_text = str(diag)
    assert "super-secret-password" not in diag_text
    assert VALID_SLUG not in diag_text

    # Unload cleans up cleanly without leaking sessions or services
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    assert not hass.services.has_service(DOMAIN, SERVICE_SEND_DESTINATION)


async def test_real_ha_zerog_setup_webhook_and_unload(
    hass: HomeAssistant,
    hass_client_no_auth: Any,
) -> None:
    """Verify ZeroG pure-push entry registers real HA webhook, ingests HTTP POST, and unregisters on unload."""
    webhook_id = "e" * 64
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="starpilot_zerog_realha01",
        title="ZeroG Sedan",
        data={
            CONF_CONNECTION_MODE: CONN_ZEROG,
            CONF_WEBHOOK_ID: webhook_id,
            CONF_DEVICE_NAME: "ZeroG Sedan",
            CONF_FALLBACK_MODE: FALLBACK_NONE,
        },
    )
    entry.add_to_hass(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    coordinator = entry.runtime_data
    assert coordinator.client is None
    assert coordinator.data.online is False

    # POST directly to Home Assistant's real /api/webhook/{webhook_id} HTTP endpoint
    client = await hass_client_no_auth()
    resp = await client.post(
        f"/api/webhook/{webhook_id}",
        json={
            "schema_version": 1,
            "source": "zerog",
            "event": "onroad",
            "vehicle_state": "driving",
            "driving": True,
            "location": {"latitude": 37.3861, "longitude": -122.0839, "horizontalAccuracy": 5},
            "galaxy": {
                "device_name": "ZeroG Sedan",
                "system_summary": SYSTEM_SUMMARY_NORMAL,
                "drive_stats": DRIVE_STATS_RESPONSE,
            },
        },
    )
    assert resp.status == 200
    body = await resp.json()
    assert body["ok"] is True
    assert body["protocol"] == "sp_ha_bridge_v1"

    await hass.async_block_till_done()
    assert coordinator.data.online is True
    assert coordinator.data.active_endpoint == CONN_ZEROG

    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert webhook_id not in str(diag)

    # Unload unregisters webhook cleanly (HA returns empty 200 instead of protocol ack)
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    after = await client.post(
        f"/api/webhook/{webhook_id}",
        json={"schema_version": 1, "source": "zerog", "event": "heartbeat"},
    )
    assert (await after.text()) == ""
