"""Tests for StarPilot ConfigFlow and OptionsFlow."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from custom_components.starpilot.api import (
    StarPilotAuthError,
    StarPilotConnectionError,
    StarPilotEndpointMismatchError,
)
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
    CONF_GEOCODER_PROXIMITY_BIAS,
    CONF_GEOCODER_URL,
    CONF_HEAVY_SCAN_INTERVAL,
    CONF_HOST,
    CONF_LOW_VOLTAGE_THRESHOLD,
    CONF_OFFLINE_SCAN_INTERVAL,
    CONF_PARKED_POLL_MODE,
    CONF_PARKED_SCAN_INTERVAL,
    CONF_PASSWORD,
    CONF_PORT,
    CONF_SHOW_SIDEBAR_DASHBOARD,
    CONN_FIRESTAR,
    CONN_LOCAL,
    DEFAULT_FIRESTAR_URL,
    FALLBACK_NONE,
    PARKED_MODE_PAUSE,
)

from .fixtures import FIRESTAR_URL, VALID_SLUG


def _make_flow(hass: HomeAssistant) -> StarPilotConfigFlow:
    flow = StarPilotConfigFlow()
    flow.hass = hass
    flow.context = {}
    return flow


def _schema_defaults(schema: object) -> dict[str, object]:
    """Extract default values from a voluptuous Schema."""
    out: dict[str, object] = {}
    for key in schema.schema:  # type: ignore[attr-defined]
        if hasattr(key, "default") and callable(key.default):
            try:
                out[str(key)] = key.default()
            except Exception:  # noqa: BLE001
                pass
    return out


async def test_firestar_link_default_url_prefilled_and_success() -> None:
    """Selecting Firestar Link pre-fills https://galaxy.firestar.link/ and accepts URL or slug."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    step2 = await flow.async_step_user({CONF_CONNECTION_MODE: CONN_FIRESTAR})
    assert step2["type"] == "form"
    assert step2["step_id"] == "firestar"
    defaults = _schema_defaults(step2["data_schema"])
    assert defaults[CONF_FIRESTAR_URL] == DEFAULT_FIRESTAR_URL
    assert CONF_PASSWORD not in defaults  # never pre-fill password
    assert step2["description_placeholders"]["firestar_example"] == DEFAULT_FIRESTAR_URL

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
                CONF_FIRESTAR_URL: f"{DEFAULT_FIRESTAR_URL}{VALID_SLUG}",
                CONF_PASSWORD: "secret",
                CONF_FALLBACK_MODE: FALLBACK_NONE,
            }
        )

    assert res["type"] == "create_entry"
    assert res["title"] == "My Civic"
    assert res["data"][CONF_FIRESTAR_URL] == FIRESTAR_URL


async def test_firestar_error_does_not_echo_password() -> None:
    """Failed auth never echoes the password back as a default value."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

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
    assert CONF_PASSWORD not in _schema_defaults(res_auth["data_schema"])


async def test_local_with_firestar_fallback_validates_fallback() -> None:
    """Fallback step pre-fills Firestar URL and surfaces fallback_cannot_connect on failure."""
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
    assert fb_form["step_id"] == "fallback"
    assert _schema_defaults(fb_form["data_schema"])[CONF_FALLBACK_FIRESTAR_URL] == DEFAULT_FIRESTAR_URL

    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(side_effect=StarPilotConnectionError("Fallback endpoint unreachable")),
    ):
        failed = await flow.async_step_fallback({CONF_FALLBACK_FIRESTAR_URL: FIRESTAR_URL})
    assert failed["errors"]["base"] == "fallback_cannot_connect"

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


async def test_tailscale_rejects_non_cgnat_and_magicdns() -> None:
    """Tailscale flow rejects hostnames and non-100.64.0.0/10 IPs."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    for bad_ip in ("comma-3x.tailnet.ts.net", "127.0.0.1", "8.8.8.8"):
        res = await flow.async_step_tailscale(
            {
                CONF_HOST: bad_ip,
                CONF_PORT: 8082,
                CONF_PASSWORD: "pw",
                CONF_FALLBACK_MODE: FALLBACK_NONE,
            }
        )
        assert res["errors"][CONF_HOST] == "invalid_tailscale_ip"


async def test_reconfigure_preserves_saved_url_defaults() -> None:
    """Reconfigure keeps existing Firestar URL default when stepping through user -> firestar."""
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

    step1 = await flow.async_step_reconfigure()
    assert step1["step_id"] == "user"
    step2 = await flow.async_step_user({CONF_CONNECTION_MODE: CONN_FIRESTAR})
    assert step2["step_id"] == "firestar"
    assert _schema_defaults(step2["data_schema"])[CONF_FIRESTAR_URL] == FIRESTAR_URL


async def test_reauth_allows_repairing_but_blocks_colliding_car() -> None:
    """Reauth allows new slug (re-pairing) but blocks colliding with another car's entry."""
    hass = HomeAssistant()
    entry1 = ConfigEntry(
        entry_id="e1",
        unique_id="starpilot_CarOne1234567890",
        data={
            CONF_CONNECTION_MODE: CONN_FIRESTAR,
            CONF_FIRESTAR_URL: FIRESTAR_URL,
            CONF_PASSWORD: "old",
            CONF_FALLBACK_MODE: FALLBACK_NONE,
        },
    )
    entry2 = ConfigEntry(
        entry_id="e2",
        unique_id="starpilot_CarTwo1234567890",
        data={},
    )
    hass.config_entries.add(entry1)
    hass.config_entries.add(entry2)
    flow = _make_flow(hass)
    flow.context = {"entry_id": "e1"}

    await flow.async_step_reauth(entry1.data)

    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(return_value={"device_name": "Car 2", "unique_id": "starpilot_CarTwo1234567890"}),
    ):
        collision = await flow.async_step_reauth_confirm(
            {CONF_FIRESTAR_URL: FIRESTAR_URL, CONF_PASSWORD: "newpw"}
        )
    assert collision["errors"]["base"] == "already_configured"

    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(return_value={"device_name": "Car 1", "unique_id": "starpilot_NewPair123456789"}),
    ):
        ok = await flow.async_step_reauth_confirm(
            {CONF_FIRESTAR_URL: FIRESTAR_URL, CONF_PASSWORD: "newpw"}
        )
    assert ok["type"] == "abort"
    assert entry1.data[CONF_PASSWORD] == "newpw"


async def test_options_flow_uses_options_flow_with_reload() -> None:
    """Options flow stores configurable polling & battery protection settings."""
    entry = ConfigEntry()
    opts_flow = StarPilotOptionsFlow()
    opts_flow.config_entry = entry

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
            CONF_SHOW_SIDEBAR_DASHBOARD: True,
            CONF_GEOCODER_URL: "",
            CONF_GEOCODER_PROXIMITY_BIAS: False,
        }
    )
    assert saved["type"] == "create_entry"
    assert saved["data"][CONF_PARKED_POLL_MODE] == PARKED_MODE_PAUSE
    assert saved["data"][CONF_LOW_VOLTAGE_THRESHOLD] == 12.2
    assert saved["data"][CONF_SHOW_SIDEBAR_DASHBOARD] is True
    assert saved["data"][CONF_GEOCODER_URL] == ""
    assert saved["data"][CONF_GEOCODER_PROXIMITY_BIAS] is False

    # Invalid geocoder URL is rejected cleanly
    bad_geo = await opts_flow.async_step_init({CONF_GEOCODER_URL: "ftp://bad.example"})
    assert bad_geo["type"] == "form"
    assert bad_geo["errors"][CONF_GEOCODER_URL] == "invalid_geocoder_url"


async def test_fallback_password_reauth_fallback_and_reconfigure_mode_swap() -> None:
    """Verify H6 fixes: blank LAN password + Firestar fallback, fallback reauth, mode swap cleanup."""
    hass = HomeAssistant()
    flow = _make_flow(hass)

    # Blank password on LAN + Firestar fallback -> fallback schema includes password field
    fb_form = await flow.async_step_local(
        {
            CONF_HOST: "galaxy.local",
            CONF_PORT: 8082,
            CONF_PASSWORD: "",
            CONF_FALLBACK_MODE: CONN_FIRESTAR,
        }
    )
    assert fb_form["step_id"] == "fallback"
    schema_keys = {str(k) for k in fb_form["data_schema"].schema}
    assert CONF_PASSWORD in schema_keys
    assert CONF_FALLBACK_FIRESTAR_URL in schema_keys

    # Endpoint mismatch surfaces endpoint_mismatch error
    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(side_effect=StarPilotEndpointMismatchError("different cars")),
    ):
        mismatch = await flow.async_step_fallback(
            {CONF_FALLBACK_FIRESTAR_URL: FIRESTAR_URL, CONF_PASSWORD: "secret"}
        )
    assert mismatch["errors"]["base"] == "endpoint_mismatch"

    # Reauth on LAN + Firestar fallback shows fallback_firestar_url and validates fallback
    entry = ConfigEntry(
        entry_id="e_fb",
        unique_id=f"starpilot_{VALID_SLUG}",
        data={
            CONF_CONNECTION_MODE: CONN_LOCAL,
            CONF_HOST: "galaxy.local",
            CONF_PORT: 8082,
            CONF_PASSWORD: "old",
            CONF_FALLBACK_MODE: CONN_FIRESTAR,
            CONF_FALLBACK_FIRESTAR_URL: FIRESTAR_URL,
        },
    )
    hass.config_entries.add(entry)
    reauth_flow = _make_flow(hass)
    reauth_flow.context = {"entry_id": "e_fb"}
    reauth_form = await reauth_flow.async_step_reauth(entry.data)
    reauth_keys = {str(k) for k in reauth_form["data_schema"].schema}
    assert CONF_FALLBACK_FIRESTAR_URL in reauth_keys

    # Reconfigure swapping primary to firestar when old fallback was firestar resets fallback to none
    reconf_flow = _make_flow(hass)
    reconf_flow.context = {"entry_id": "e_fb"}
    await reconf_flow.async_step_reconfigure()
    step2 = await reconf_flow.async_step_user({CONF_CONNECTION_MODE: CONN_FIRESTAR})
    assert _schema_defaults(step2["data_schema"])[CONF_FALLBACK_MODE] == FALLBACK_NONE
    with patch(
        "custom_components.starpilot.config_flow.StarPilotGalaxyClient.async_validate_connection",
        new=AsyncMock(return_value={"device_name": "My Civic", "unique_id": f"starpilot_{VALID_SLUG}"}),
    ):
        done = await reconf_flow.async_step_firestar(
            {
                CONF_FIRESTAR_URL: FIRESTAR_URL,
                CONF_PASSWORD: "pw",
                CONF_FALLBACK_MODE: FALLBACK_NONE,
            }
        )
    assert done["type"] == "abort"
    assert CONF_HOST not in entry.data
    assert CONF_FALLBACK_FIRESTAR_URL not in entry.data
