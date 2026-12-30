"""Tests for StarPilot ConfigFlow and OptionsFlow."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.starpilot.api import StarPilotAuthError, StarPilotConnectionError
from custom_components.starpilot.config_flow import (
    StarPilotConfigFlow,
    StarPilotOptionsFlow,
    build_endpoints_from_data,
)
from custom_components.starpilot.const import (
    CONF_ACTIVE_SCAN_INTERVAL,
    CONF_CONNECTION_MODE,
    CONF_ENABLE_SENTRY_POLLING,
    CONF_FALLBACK_FIRESTAR_URL,
    CONF_FALLBACK_MODE,
    CONF_FIRESTAR_URL,
    CONF_HEAVY_SCAN_INTERVAL,
    CONF_HOST,
    CONF_LOW_VOLTAGE_THRESHOLD,
    CONF_OFFLINE_SCAN_INTERVAL,
    CONF_PARKED_POLL_MODE,
    CONF_PARKED_SCAN_INTERVAL,
    CONF_PASSWORD,
    CONF_PORT,
    CONN_FIRESTAR,
    CONN_LOCAL,
    CONN_TAILSCALE,
    FALLBACK_NONE,
    PARKED_MODE_PAUSE,
)

from .fixtures import FIRESTAR_URL, VALID_SLUG


def _make_flow(hass: HomeAssistant) -> StarPilotConfigFlow:
    flow = StarPilotConfigFlow()
    flow.hass = hass
    flow.context = {}
    return flow


async def test_firestar_link_config_flow_success() -> None:
    """Primary Firestar Link flow validates and creates an entry."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    step1 = await flow.async_step_user()
    assert step1["type"] == "form"
    assert step1["step_id"] == "user"

    step2 = await flow.async_step_user({CONF_CONNECTION_MODE: CONN_FIRESTAR})
    assert step2["type"] == "form"
    assert step2["step_id"] == "firestar"

    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(
            return_value={
                "device_name": "My Civic",
                "unique_id": f"starpilot_{VALID_SLUG}",
            }
        ),
    ):
        res = await flow.async_step_firestar(
            {
                CONF_FIRESTAR_URL: VALID_SLUG,
                CONF_PASSWORD: "secret",
                CONF_FALLBACK_MODE: FALLBACK_NONE,
            }
        )

    assert res["type"] == "create_entry"
    assert res["title"] == "My Civic"
    assert res["data"][CONF_FIRESTAR_URL] == FIRESTAR_URL
    assert res["data"][CONF_CONNECTION_MODE] == CONN_FIRESTAR


async def test_firestar_invalid_url_and_auth_errors() -> None:
    """Invalid Firestar URL and bad password report clean form errors."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    res_bad_url = await flow.async_step_firestar(
        {
            CONF_FIRESTAR_URL: "https://not-firestar.example/abc",
            CONF_PASSWORD: "secret",
            CONF_FALLBACK_MODE: FALLBACK_NONE,
        }
    )
    assert res_bad_url["type"] == "form"
    assert res_bad_url["errors"][CONF_FIRESTAR_URL] == "invalid_firestar_url"

    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(side_effect=StarPilotAuthError("bad pw")),
    ):
        res_auth = await flow.async_step_firestar(
            {
                CONF_FIRESTAR_URL: FIRESTAR_URL,
                CONF_PASSWORD: "wrong",
                CONF_FALLBACK_MODE: FALLBACK_NONE,
            }
        )
    assert res_auth["type"] == "form"
    assert res_auth["errors"]["base"] == "invalid_auth"


async def test_local_with_firestar_fallback_flow() -> None:
    """Local LAN primary + Firestar Link fallback builds both endpoints."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    fb_form = await flow.async_step_local(
        {
            CONF_HOST: "galaxy.local",
            CONF_PORT: 8082,
            CONF_PASSWORD: "secret",
            CONF_FALLBACK_MODE: CONN_FIRESTAR,
        }
    )
    assert fb_form["type"] == "form"
    assert fb_form["step_id"] == "fallback"

    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(
            return_value={
                "device_name": "Roadrunner",
                "unique_id": f"starpilot_{VALID_SLUG}",
            }
        ),
    ):
        res = await flow.async_step_fallback({CONF_FALLBACK_FIRESTAR_URL: FIRESTAR_URL})

    assert res["type"] == "create_entry"
    endpoints = build_endpoints_from_data(res["data"])
    assert [ep.mode for ep in endpoints] == [CONN_LOCAL, CONN_FIRESTAR]


async def test_tailscale_rejects_magicdns_hostname() -> None:
    """Tailscale flow enforces literal IPv4 address."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    res = await flow.async_step_tailscale(
        {
            CONF_HOST: "comma-3x.tailnet.ts.net",
            CONF_PORT: 8082,
            CONF_PASSWORD: "pw",
            CONF_FALLBACK_MODE: FALLBACK_NONE,
        }
    )
    assert res["type"] == "form"
    assert res["errors"][CONF_HOST] == "invalid_tailscale_ip"


async def test_zeroconf_discovery_prefills_local_form() -> None:
    """mDNS discovery of galaxy.local opens pre-populated local LAN form."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    discovery = SimpleNamespace(hostname="galaxy.local.", host="192.168.1.44", port=8082)
    res = await flow.async_step_zeroconf(discovery)
    assert res["type"] == "form"
    assert res["step_id"] == "local"


async def test_reauth_flow_updates_credentials() -> None:
    """Reauth updates password and reloads entry."""
    hass = HomeAssistant()
    entry = ConfigEntry(
        entry_id="e1",
        data={
            CONF_CONNECTION_MODE: CONN_FIRESTAR,
            CONF_FIRESTAR_URL: FIRESTAR_URL,
            CONF_PASSWORD: "old",
            CONF_FALLBACK_MODE: FALLBACK_NONE,
        },
    )
    hass.config_entries.add(entry)
    flow = _make_flow(hass)
    flow.context = {"entry_id": "e1"}

    form = await flow.async_step_reauth(entry.data)
    assert form["step_id"] == "reauth_confirm"

    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(return_value={"device_name": "My Civic", "unique_id": "starpilot_x"}),
    ):
        res = await flow.async_step_reauth_confirm(
            {CONF_FIRESTAR_URL: FIRESTAR_URL, CONF_PASSWORD: "newpw"}
        )

    assert res["type"] == "abort"
    assert entry.data[CONF_PASSWORD] == "newpw"


async def test_options_flow_saves_battery_safe_settings() -> None:
    """Options flow stores configurable polling & battery protection thresholds."""
    entry = ConfigEntry()
    opts_flow = StarPilotOptionsFlow(entry)

    form = await opts_flow.async_step_init()
    assert form["type"] == "form"

    saved = await opts_flow.async_step_init(
        {
            CONF_ACTIVE_SCAN_INTERVAL: 20,
            CONF_HEAVY_SCAN_INTERVAL: 600,
            CONF_PARKED_POLL_MODE: PARKED_MODE_PAUSE,
            CONF_PARKED_SCAN_INTERVAL: 900,
            CONF_OFFLINE_SCAN_INTERVAL: 180,
            CONF_LOW_VOLTAGE_THRESHOLD: 12.2,
            CONF_ENABLE_SENTRY_POLLING: False,
        }
    )
    assert saved["type"] == "create_entry"
    assert saved["data"][CONF_PARKED_POLL_MODE] == PARKED_MODE_PAUSE
    assert saved["data"][CONF_LOW_VOLTAGE_THRESHOLD] == 12.2
