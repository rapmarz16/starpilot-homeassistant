"""Config flow and options flow for the StarPilot integration."""

from __future__ import annotations

from collections.abc import Mapping
from ipaddress import IPv4Address, ip_address
import logging
import secrets
from typing import Any

import aiohttp
import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    GalaxyEndpoint,
    StarPilotAuthError,
    StarPilotConnectionError,
    StarPilotEndpointMismatchError,
    StarPilotError,
    StarPilotGalaxyClient,
    normalize_firestar_slug,
    normalize_local_host,
)
from .const import (
    CONF_ACTIVE_SCAN_INTERVAL,
    CONF_ARRIVAL_LEAD_MINUTES,
    CONF_CLOUDHOOK_URL,
    CONF_CONNECTION_MODE,
    CONF_DEVICE_NAME,
    CONF_ENABLE_SENTRY_POLLING,
    CONF_FALLBACK_FIRESTAR_URL,
    CONF_FALLBACK_HOST,
    CONF_FALLBACK_MODE,
    CONF_FALLBACK_PORT,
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
    CONF_WEBHOOK_ID,
    CONN_FIRESTAR,
    CONN_LOCAL,
    CONN_TAILSCALE,
    CONN_ZEROG,
    DEFAULT_ACTIVE_SCAN_INTERVAL,
    DEFAULT_ARRIVAL_LEAD_MINUTES,
    DEFAULT_ENABLE_SENTRY_POLLING,
    DEFAULT_FIRESTAR_URL,
    DEFAULT_GEOCODER_PROXIMITY_BIAS,
    DEFAULT_GEOCODER_URL,
    DEFAULT_HEAVY_SCAN_INTERVAL,
    DEFAULT_LOCAL_HOST,
    DEFAULT_LOCAL_PORT,
    DEFAULT_LOW_VOLTAGE_THRESHOLD,
    DEFAULT_NAME,
    DEFAULT_OFFLINE_SCAN_INTERVAL,
    DEFAULT_PARKED_POLL_MODE,
    DEFAULT_PARKED_SCAN_INTERVAL,
    DEFAULT_SHOW_SIDEBAR_DASHBOARD,
    DOMAIN,
    FALLBACK_NONE,
    PARKED_MODE_HEARTBEAT_ONLY,
    PARKED_MODE_NORMAL,
    PARKED_MODE_PAUSE,
)
from .geocoding import validate_geocoder_url
from .webhook import async_delete_cloudhook, async_generate_or_create_webhook_url

_LOGGER = logging.getLogger(__name__)
ZEROG_SOURCE_SHORTHAND = "rapmarz16/starpilot-homeassistant"


def build_endpoints_from_data(data: Mapping[str, Any]) -> list[GalaxyEndpoint]:
    """Construct primary and optional fallback GalaxyEndpoint objects from config data."""
    endpoints: list[GalaxyEndpoint] = []

    mode = data[CONF_CONNECTION_MODE]
    if mode == CONN_ZEROG:
        pass  # ZeroG pushes to HA's webhook; only optional direct fallback uses HTTP endpoints.
    elif mode == CONN_FIRESTAR:
        endpoints.append(GalaxyEndpoint.from_firestar(data[CONF_FIRESTAR_URL]))
    elif mode == CONN_LOCAL:
        endpoints.append(
            GalaxyEndpoint.from_local(
                data[CONF_HOST], int(data.get(CONF_PORT, DEFAULT_LOCAL_PORT))
            )
        )
    elif mode == CONN_TAILSCALE:
        endpoints.append(
            GalaxyEndpoint.from_tailscale(
                data[CONF_HOST], int(data.get(CONF_PORT, DEFAULT_LOCAL_PORT))
            )
        )
    else:
        raise ValueError(f"Unknown connection mode: {mode}")

    fallback_mode = data.get(CONF_FALLBACK_MODE, FALLBACK_NONE)
    if fallback_mode == CONN_FIRESTAR and data.get(CONF_FALLBACK_FIRESTAR_URL):
        endpoints.append(GalaxyEndpoint.from_firestar(data[CONF_FALLBACK_FIRESTAR_URL]))
    elif fallback_mode == CONN_LOCAL and data.get(CONF_FALLBACK_HOST):
        endpoints.append(
            GalaxyEndpoint.from_local(
                data[CONF_FALLBACK_HOST],
                int(data.get(CONF_FALLBACK_PORT, DEFAULT_LOCAL_PORT)),
            )
        )
    elif fallback_mode == CONN_TAILSCALE and data.get(CONF_FALLBACK_HOST):
        endpoints.append(
            GalaxyEndpoint.from_tailscale(
                data[CONF_FALLBACK_HOST],
                int(data.get(CONF_FALLBACK_PORT, DEFAULT_LOCAL_PORT)),
            )
        )

    return endpoints


def _fallback_selector(exclude_mode: str) -> SelectSelector:
    """Build selector for optional secondary connection mode."""
    none_label = (
        "None (ZeroG push only)"
        if exclude_mode == CONN_ZEROG
        else "None (single endpoint)"
    )
    options = [SelectOptionDict(value=FALLBACK_NONE, label=none_label)]
    if exclude_mode != CONN_FIRESTAR:
        options.append(
            SelectOptionDict(
                value=CONN_FIRESTAR, label="Firestar Link (galaxy.firestar.link)"
            )
        )
    if exclude_mode != CONN_LOCAL:
        options.append(
            SelectOptionDict(value=CONN_LOCAL, label="Local LAN (galaxy.local / IP)")
        )
    if exclude_mode != CONN_TAILSCALE:
        options.append(SelectOptionDict(value=CONN_TAILSCALE, label="Tailscale IPv4"))
    return SelectSelector(
        SelectSelectorConfig(options=options, mode=SelectSelectorMode.DROPDOWN)
    )


def _prune_unused_endpoint_keys(data: dict[str, Any]) -> dict[str, Any]:
    """Return entry data stripped of stale primary/fallback keys after mode changes."""
    cleaned = dict(data)
    mode = cleaned.get(CONF_CONNECTION_MODE)
    if mode == CONN_ZEROG:
        cleaned.pop(CONF_FIRESTAR_URL, None)
        cleaned.pop(CONF_HOST, None)
        cleaned.pop(CONF_PORT, None)
    elif mode == CONN_FIRESTAR:
        cleaned.pop(CONF_WEBHOOK_ID, None)
        cleaned.pop(CONF_CLOUDHOOK_URL, None)
        cleaned.pop(CONF_HOST, None)
        cleaned.pop(CONF_PORT, None)
    else:
        cleaned.pop(CONF_WEBHOOK_ID, None)
        cleaned.pop(CONF_CLOUDHOOK_URL, None)
        cleaned.pop(CONF_FIRESTAR_URL, None)

    fb_mode = cleaned.get(CONF_FALLBACK_MODE, FALLBACK_NONE)
    if fb_mode == mode:
        fb_mode = FALLBACK_NONE
        cleaned[CONF_FALLBACK_MODE] = FALLBACK_NONE

    if fb_mode == FALLBACK_NONE:
        cleaned.pop(CONF_FALLBACK_FIRESTAR_URL, None)
        cleaned.pop(CONF_FALLBACK_HOST, None)
        cleaned.pop(CONF_FALLBACK_PORT, None)
        if mode == CONN_ZEROG:
            cleaned.pop(CONF_PASSWORD, None)
    elif fb_mode == CONN_FIRESTAR:
        cleaned.pop(CONF_FALLBACK_HOST, None)
        cleaned.pop(CONF_FALLBACK_PORT, None)
    else:
        cleaned.pop(CONF_FALLBACK_FIRESTAR_URL, None)
    return cleaned


def _entry_firestar_slugs(entry: ConfigEntry) -> set[str]:
    """Return any Firestar slugs referenced by an existing config entry."""
    slugs: set[str] = set()
    uid = getattr(entry, "unique_id", None)
    if isinstance(uid, str) and uid.startswith("starpilot_"):
        candidate = uid.removeprefix("starpilot_")
        try:
            slugs.add(normalize_firestar_slug(candidate))
        except ValueError:
            pass
    for key in (CONF_FIRESTAR_URL, CONF_FALLBACK_FIRESTAR_URL):
        raw = entry.data.get(key)
        if isinstance(raw, str) and raw:
            try:
                slugs.add(normalize_firestar_slug(raw))
            except ValueError:
                pass
    return slugs


class StarPilotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for StarPilot."""

    VERSION = 1

    def __init__(self) -> None:
        self._pending_data: dict[str, Any] = {}
        self._reauth_entry: ConfigEntry | None = None
        self._reconfigure_entry: ConfigEntry | None = None
        self._primary_supplied_password: bool = False
        self._created_cloudhook_wid: str | None = None
        self._discovered_host: str | None = None
        self._discovered_port: int = DEFAULT_LOCAL_PORT
        self._discovered_name: str = DEFAULT_NAME

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return StarPilotOptionsFlow()

    def _entry_with_unique_id_exists(
        self, unique_id: str, *, exclude_entry_id: str | None = None
    ) -> bool:
        """Return True if another config entry already owns unique_id or its Firestar slug."""
        entries_fn = getattr(self.hass.config_entries, "async_entries", None)
        if not callable(entries_fn):
            return False
        target_slug: str | None = None
        if unique_id.startswith("starpilot_"):
            try:
                target_slug = normalize_firestar_slug(unique_id.removeprefix("starpilot_"))
            except ValueError:
                target_slug = None
        for entry in entries_fn(DOMAIN):
            if entry.entry_id == exclude_entry_id:
                continue
            if entry.unique_id == unique_id:
                return True
            if target_slug and target_slug in _entry_firestar_slugs(entry):
                return True
        return False

    def _entry_uses_local_host(self, host: str) -> bool:
        """Return True if an existing config entry already targets this LAN IPv4."""
        entries_fn = getattr(self.hass.config_entries, "async_entries", None)
        if not callable(entries_fn):
            return False
        for entry in entries_fn(DOMAIN):
            if entry.data.get(CONF_HOST) == host or entry.data.get(CONF_FALLBACK_HOST) == host:
                return True
        return False

    async def async_step_zeroconf(self, discovery_info: Any) -> ConfigFlowResult:
        """Handle passive mDNS discovery of StarPilot Galaxy (_sp-galaxy._tcp.local.)."""
        raw_host: str | None = None
        for addr in getattr(discovery_info, "ip_addresses", ()) or ():
            if isinstance(addr, IPv4Address):
                raw_host = str(addr)
                break
            if isinstance(addr, str):
                try:
                    parsed = ip_address(addr)
                except ValueError:
                    continue
                if isinstance(parsed, IPv4Address):
                    raw_host = str(parsed)
                    break
        if raw_host is None:
            fallback_host = getattr(discovery_info, "host", None)
            if isinstance(fallback_host, str) and fallback_host.strip():
                raw_host = fallback_host.strip()

        if not raw_host:
            return self.async_abort(reason="cannot_connect")

        try:
            host = normalize_local_host(raw_host)
            addr_obj = ip_address(host)
            if not isinstance(addr_obj, IPv4Address):
                return self.async_abort(reason="cannot_connect")
        except ValueError:
            return self.async_abort(reason="cannot_connect")

        raw_port = getattr(discovery_info, "port", None)
        port = (
            int(raw_port)
            if isinstance(raw_port, int) and 1 <= raw_port <= 65535
            else DEFAULT_LOCAL_PORT
        )

        if self._entry_uses_local_host(host):
            return self.async_abort(reason="already_configured")

        probe_data = {
            CONF_CONNECTION_MODE: CONN_LOCAL,
            CONF_HOST: host,
            CONF_PORT: port,
            CONF_PASSWORD: "",
        }
        try:
            info = await self._async_probe(probe_data, validate_fallback=False)
        except StarPilotAuthError:
            # Local Galaxy responded and simply requires a password on LAN.
            device_name = DEFAULT_NAME
            unique_id = f"starpilot_local_{host.replace('.', '_')}"
        except (StarPilotConnectionError, StarPilotError, ValueError):
            return self.async_abort(reason="cannot_connect")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Ignoring unexpected error during StarPilot Zeroconf probe", exc_info=True)
            return self.async_abort(reason="cannot_connect")
        else:
            device_name = info.get("device_name") or DEFAULT_NAME
            unique_id = info["unique_id"]

        if self._entry_with_unique_id_exists(unique_id):
            return self.async_abort(reason="already_configured")

        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured()

        self._discovered_host = host
        self._discovered_port = port
        self._discovered_name = device_name
        self.context["title_placeholders"] = {"name": device_name, "host": host}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Let the user choose ZeroG push (with LAN prefilled) or Local LAN for a discovered comma."""
        assert self._discovered_host is not None
        if user_input is not None:
            mode = user_input[CONF_CONNECTION_MODE]
            self._primary_supplied_password = False
            if mode == CONN_ZEROG:
                self._pending_data = {
                    CONF_CONNECTION_MODE: CONN_ZEROG,
                    CONF_DEVICE_NAME: self._discovered_name,
                    CONF_FALLBACK_MODE: CONN_LOCAL,
                    CONF_FALLBACK_HOST: self._discovered_host,
                    CONF_FALLBACK_PORT: self._discovered_port,
                }
                return await self.async_step_zerog()
            self._pending_data = {
                CONF_CONNECTION_MODE: CONN_LOCAL,
                CONF_HOST: self._discovered_host,
                CONF_PORT: self._discovered_port,
                CONF_DEVICE_NAME: self._discovered_name,
            }
            return await self.async_step_local()

        schema = vol.Schema(
            {
                vol.Required(CONF_CONNECTION_MODE, default=CONN_ZEROG): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=CONN_ZEROG,
                                label="ZeroG Module (Real-time push + prefilled LAN fallback) — Recommended",
                            ),
                            SelectOptionDict(
                                value=CONN_LOCAL,
                                label="Local LAN (Direct polling on home Wi-Fi)",
                            ),
                        ],
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(
            step_id="zeroconf_confirm",
            data_schema=schema,
            description_placeholders={
                "name": self._discovered_name,
                "host": self._discovered_host,
            },
        )

    async def _async_probe(
        self,
        data: Mapping[str, Any],
        *,
        validate_fallback: bool = False,
    ) -> dict[str, Any]:
        """Validate endpoints using an isolated DummyCookieJar session that is always closed."""
        endpoints = build_endpoints_from_data(data)
        shared = async_get_clientsession(self.hass)
        connector = getattr(shared, "connector", None)
        if connector is not None:
            session = aiohttp.ClientSession(
                connector=connector,
                connector_owner=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
        else:
            session = aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar())
        try:
            client = StarPilotGalaxyClient(
                session,
                endpoints,
                password=data.get(CONF_PASSWORD, ""),
            )
            return await client.async_validate_connection(
                validate_fallback=validate_fallback
            )
        finally:
            await session.close()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: Choose primary connection mode (ZeroG push recommended)."""
        if user_input is not None:
            mode = user_input[CONF_CONNECTION_MODE]
            if self._reconfigure_entry is not None:
                # Preserve existing defaults during reconfigure instead of wiping them,
                # but reset fallback if it collides with the newly selected primary mode.
                self._pending_data[CONF_CONNECTION_MODE] = mode
                if self._pending_data.get(CONF_FALLBACK_MODE) == mode:
                    self._pending_data[CONF_FALLBACK_MODE] = FALLBACK_NONE
            else:
                self._pending_data = {CONF_CONNECTION_MODE: mode}
            self._primary_supplied_password = False
            if mode == CONN_ZEROG:
                return await self.async_step_zerog()
            if mode == CONN_FIRESTAR:
                return await self.async_step_firestar()
            if mode == CONN_LOCAL:
                return await self.async_step_local()
            return await self.async_step_tailscale()

        default_mode = self._pending_data.get(CONF_CONNECTION_MODE, CONN_ZEROG)
        schema = vol.Schema(
            {
                vol.Required(CONF_CONNECTION_MODE, default=default_mode): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=CONN_ZEROG,
                                label="ZeroG Module (Real-time push, StarPilot testing) — Recommended",
                            ),
                            SelectOptionDict(
                                value=CONN_FIRESTAR,
                                label="Firestar Link (galaxy.firestar.link)",
                            ),
                            SelectOptionDict(
                                value=CONN_LOCAL,
                                label="Local LAN (galaxy.local / IP)",
                            ),
                            SelectOptionDict(
                                value=CONN_TAILSCALE,
                                label="Tailscale IPv4 (100.x.y.z)",
                            ),
                        ],
                        mode=SelectSelectorMode.LIST,
                    )
                )
            }
        )
        return self.async_show_form(step_id="user", data_schema=schema)

    async def async_step_zerog(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2 (Preferred): Configure ZeroG push webhook with optional direct fallback."""
        webhook_id = self._pending_data.get(CONF_WEBHOOK_ID)
        if not isinstance(webhook_id, str) or len(webhook_id) < 32:
            webhook_id = secrets.token_hex(32)
            self._pending_data[CONF_WEBHOOK_ID] = webhook_id

        webhook_url, cloudhook_url, created_new = await async_generate_or_create_webhook_url(
            self.hass,
            webhook_id,
            existing_cloudhook_url=self._pending_data.get(CONF_CLOUDHOOK_URL),
        )
        if cloudhook_url:
            self._pending_data[CONF_CLOUDHOOK_URL] = cloudhook_url
            if created_new:
                self._created_cloudhook_wid = webhook_id

        if user_input is not None:
            device_name = (
                str(user_input.get(CONF_DEVICE_NAME) or "").strip() or DEFAULT_NAME
            )
            fb_mode = user_input.get(CONF_FALLBACK_MODE, FALLBACK_NONE)
            self._pending_data.update(
                {
                    CONF_CONNECTION_MODE: CONN_ZEROG,
                    CONF_WEBHOOK_ID: webhook_id,
                    CONF_DEVICE_NAME: device_name,
                    CONF_FALLBACK_MODE: fb_mode,
                }
            )
            if fb_mode != FALLBACK_NONE:
                return await self.async_step_fallback()

            clean_data = _prune_unused_endpoint_keys(self._pending_data)
            self._created_cloudhook_wid = None
            if self._reconfigure_entry is not None:
                return self.async_update_reload_and_abort(
                    self._reconfigure_entry,
                    title=device_name,
                    data=clean_data,
                )

            # Use an independent random unique_id (never expose a prefix of the secret webhook_id).
            unique_id = f"starpilot_zerog_{secrets.token_hex(8)}"
            await self.async_set_unique_id(unique_id)
            self._abort_if_unique_id_configured()
            return self.async_create_entry(title=device_name, data=clean_data)

        default_name = (
            self._pending_data.get(CONF_DEVICE_NAME)
            or (self._reconfigure_entry.title if self._reconfigure_entry else None)
            or DEFAULT_NAME
        )
        schema = vol.Schema(
            {
                vol.Required(CONF_DEVICE_NAME, default=default_name): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.TEXT)
                ),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_ZEROG),
            }
        )
        local_galaxy_hint = ""
        if self._discovered_host:
            port_part = (
                "" if self._discovered_port == 80 else f":{self._discovered_port}"
            )
            local_galaxy_hint = (
                f"\n\nDiscovered local Galaxy UI: `http://{self._discovered_host}{port_part}`"
            )
        return self.async_show_form(
            step_id="zerog",
            data_schema=schema,
            description_placeholders={
                "webhook_url": webhook_url,
                "zerog_source": ZEROG_SOURCE_SHORTHAND,
                "local_galaxy_hint": local_galaxy_hint,
            },
        )

    async def async_step_firestar(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2a: Configure Firestar Link connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            raw_url = user_input[CONF_FIRESTAR_URL]
            self._pending_data[CONF_FIRESTAR_URL] = raw_url
            self._pending_data[CONF_FALLBACK_MODE] = user_input.get(
                CONF_FALLBACK_MODE, FALLBACK_NONE
            )
            try:
                ep = GalaxyEndpoint.from_firestar(raw_url)
            except ValueError:
                errors[CONF_FIRESTAR_URL] = "invalid_firestar_url"
            else:
                self._pending_data.update(
                    {
                        CONF_CONNECTION_MODE: CONN_FIRESTAR,
                        CONF_FIRESTAR_URL: ep.base_url,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    }
                )
                self._primary_supplied_password = bool(user_input[CONF_PASSWORD])
                if self._pending_data[CONF_FALLBACK_MODE] != FALLBACK_NONE:
                    return await self.async_step_fallback()
                return await self._async_validate_and_finish("firestar", errors)

        return self.async_show_form(
            step_id="firestar",
            data_schema=self._firestar_schema(),
            errors=errors,
            description_placeholders={"firestar_example": DEFAULT_FIRESTAR_URL},
        )

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2b: Configure Local LAN connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._pending_data[CONF_HOST] = user_input[CONF_HOST].strip()
            self._pending_data[CONF_PORT] = int(user_input[CONF_PORT])
            self._pending_data[CONF_FALLBACK_MODE] = user_input.get(
                CONF_FALLBACK_MODE, FALLBACK_NONE
            )
            try:
                ep = GalaxyEndpoint.from_local(
                    user_input[CONF_HOST], int(user_input[CONF_PORT])
                )
            except ValueError:
                errors[CONF_HOST] = "invalid_host"
            else:
                host_clean = ep.base_url.removeprefix("http://").split(":", 1)[0]
                self._pending_data.update(
                    {
                        CONF_CONNECTION_MODE: CONN_LOCAL,
                        CONF_HOST: host_clean,
                        CONF_PORT: int(user_input[CONF_PORT]),
                        CONF_PASSWORD: user_input.get(CONF_PASSWORD, ""),
                    }
                )
                self._primary_supplied_password = bool(user_input.get(CONF_PASSWORD, ""))
                if self._pending_data[CONF_FALLBACK_MODE] != FALLBACK_NONE:
                    return await self.async_step_fallback()
                return await self._async_validate_and_finish("local", errors)

        return self.async_show_form(
            step_id="local",
            data_schema=self._local_schema(),
            errors=errors,
            description_placeholders={"local_example": DEFAULT_LOCAL_HOST},
        )

    async def async_step_tailscale(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2c: Configure Tailscale IPv4 connection."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._pending_data[CONF_HOST] = user_input[CONF_HOST].strip()
            self._pending_data[CONF_PORT] = int(user_input[CONF_PORT])
            self._pending_data[CONF_FALLBACK_MODE] = user_input.get(
                CONF_FALLBACK_MODE, FALLBACK_NONE
            )
            try:
                ep = GalaxyEndpoint.from_tailscale(
                    user_input[CONF_HOST], int(user_input[CONF_PORT])
                )
            except ValueError:
                errors[CONF_HOST] = "invalid_tailscale_ip"
            else:
                host_ip = ep.base_url.removeprefix("http://").split(":", 1)[0]
                self._pending_data.update(
                    {
                        CONF_CONNECTION_MODE: CONN_TAILSCALE,
                        CONF_HOST: host_ip,
                        CONF_PORT: int(user_input[CONF_PORT]),
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                    }
                )
                self._primary_supplied_password = bool(user_input[CONF_PASSWORD])
                if self._pending_data[CONF_FALLBACK_MODE] != FALLBACK_NONE:
                    return await self.async_step_fallback()
                return await self._async_validate_and_finish("tailscale", errors)

        return self.async_show_form(
            step_id="tailscale",
            data_schema=self._tailscale_schema(),
            errors=errors,
        )

    async def async_step_fallback(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optional Step 3: Configure secondary fallback endpoint."""
        errors: dict[str, str] = {}
        fb_mode = self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE)

        if user_input is not None:
            if CONF_PASSWORD in user_input:
                self._pending_data[CONF_PASSWORD] = user_input[CONF_PASSWORD]
            try:
                if fb_mode == CONN_FIRESTAR:
                    self._pending_data[CONF_FALLBACK_FIRESTAR_URL] = user_input[
                        CONF_FALLBACK_FIRESTAR_URL
                    ]
                    ep = GalaxyEndpoint.from_firestar(
                        user_input[CONF_FALLBACK_FIRESTAR_URL]
                    )
                    self._pending_data[CONF_FALLBACK_FIRESTAR_URL] = ep.base_url
                elif fb_mode == CONN_LOCAL:
                    self._pending_data[CONF_FALLBACK_HOST] = user_input[
                        CONF_FALLBACK_HOST
                    ].strip()
                    self._pending_data[CONF_FALLBACK_PORT] = int(
                        user_input[CONF_FALLBACK_PORT]
                    )
                    ep = GalaxyEndpoint.from_local(
                        user_input[CONF_FALLBACK_HOST],
                        int(user_input[CONF_FALLBACK_PORT]),
                    )
                    self._pending_data[CONF_FALLBACK_HOST] = (
                        ep.base_url.removeprefix("http://").split(":", 1)[0]
                    )
                elif fb_mode == CONN_TAILSCALE:
                    self._pending_data[CONF_FALLBACK_HOST] = user_input[
                        CONF_FALLBACK_HOST
                    ].strip()
                    self._pending_data[CONF_FALLBACK_PORT] = int(
                        user_input[CONF_FALLBACK_PORT]
                    )
                    ep = GalaxyEndpoint.from_tailscale(
                        user_input[CONF_FALLBACK_HOST],
                        int(user_input[CONF_FALLBACK_PORT]),
                    )
                    self._pending_data[CONF_FALLBACK_HOST] = (
                        ep.base_url.removeprefix("http://").split(":", 1)[0]
                    )
            except ValueError:
                if fb_mode == CONN_FIRESTAR:
                    errors[CONF_FALLBACK_FIRESTAR_URL] = "invalid_firestar_url"
                elif fb_mode == CONN_TAILSCALE:
                    errors[CONF_FALLBACK_HOST] = "invalid_tailscale_ip"
                else:
                    errors[CONF_FALLBACK_HOST] = "invalid_host"
            else:
                return await self._async_validate_and_finish(
                    "fallback", errors, validate_fallback=True
                )

        return self.async_show_form(
            step_id="fallback", data_schema=self._fallback_schema(), errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication when Galaxy password or Firestar pairing changes."""
        get_reauth = getattr(self, "_get_reauth_entry", None)
        if callable(get_reauth):
            self._reauth_entry = get_reauth()
        else:
            self._reauth_entry = self.hass.config_entries.async_get_entry(
                self.context["entry_id"]
            )
        self._pending_data = dict(entry_data)
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ask user for updated password / Firestar Link URL."""
        errors: dict[str, str] = {}
        assert self._reauth_entry is not None
        is_primary_firestar = self._pending_data.get(CONF_CONNECTION_MODE) == CONN_FIRESTAR
        is_fallback_firestar = self._pending_data.get(CONF_FALLBACK_MODE) == CONN_FIRESTAR

        if user_input is not None:
            updated = dict(self._pending_data)
            updated[CONF_PASSWORD] = user_input[CONF_PASSWORD]
            if is_primary_firestar and CONF_FIRESTAR_URL in user_input:
                try:
                    ep = GalaxyEndpoint.from_firestar(user_input[CONF_FIRESTAR_URL])
                    updated[CONF_FIRESTAR_URL] = ep.base_url
                except ValueError:
                    errors[CONF_FIRESTAR_URL] = "invalid_firestar_url"
            if is_fallback_firestar and CONF_FALLBACK_FIRESTAR_URL in user_input:
                try:
                    fb_ep = GalaxyEndpoint.from_firestar(
                        user_input[CONF_FALLBACK_FIRESTAR_URL]
                    )
                    updated[CONF_FALLBACK_FIRESTAR_URL] = fb_ep.base_url
                except ValueError:
                    errors[CONF_FALLBACK_FIRESTAR_URL] = "invalid_firestar_url"

            if not errors:
                has_fallback = updated.get(CONF_FALLBACK_MODE, FALLBACK_NONE) != FALLBACK_NONE
                try:
                    info = await self._async_probe(
                        updated, validate_fallback=has_fallback
                    )
                except StarPilotAuthError:
                    errors["base"] = "invalid_auth"
                except StarPilotEndpointMismatchError:
                    errors["base"] = "endpoint_mismatch"
                except StarPilotConnectionError as err:
                    if "Fallback endpoint" in str(err):
                        errors["base"] = "fallback_cannot_connect"
                    else:
                        errors["base"] = "cannot_connect"
                except StarPilotError:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error during StarPilot reauth")
                    errors["base"] = "unknown"
                else:
                    # Allow Firestar re-pairing (new slug), but prevent colliding with another car.
                    if self._entry_with_unique_id_exists(
                        info["unique_id"],
                        exclude_entry_id=self._reauth_entry.entry_id,
                    ):
                        errors["base"] = "already_configured"
                    else:
                        return self.async_update_reload_and_abort(
                            self._reauth_entry,
                            data=_prune_unused_endpoint_keys(updated),
                        )

        fields: dict[Any, Any] = {}
        if is_primary_firestar:
            fields[
                vol.Required(
                    CONF_FIRESTAR_URL,
                    default=self._pending_data.get(
                        CONF_FIRESTAR_URL, DEFAULT_FIRESTAR_URL
                    ),
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        if is_fallback_firestar:
            fields[
                vol.Required(
                    CONF_FALLBACK_FIRESTAR_URL,
                    default=self._pending_data.get(
                        CONF_FALLBACK_FIRESTAR_URL, DEFAULT_FIRESTAR_URL
                    ),
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        # Never pre-fill password field on reauth form.
        fields[vol.Required(CONF_PASSWORD)] = TextSelector(
            TextSelectorConfig(type=TextSelectorType.PASSWORD)
        )
        return self.async_show_form(
            step_id="reauth_confirm", data_schema=vol.Schema(fields), errors=errors
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow users to reconfigure connection mode/endpoints without losing history."""
        get_reconf = getattr(self, "_get_reconfigure_entry", None)
        if callable(get_reconf):
            self._reconfigure_entry = get_reconf()
        else:
            self._reconfigure_entry = self.hass.config_entries.async_get_entry(
                self.context["entry_id"]
            )
        assert self._reconfigure_entry is not None
        self._pending_data = dict(self._reconfigure_entry.data)
        return await self.async_step_user()

    async def _async_validate_and_finish(
        self,
        step_id: str,
        errors: dict[str, str],
        *,
        validate_fallback: bool = False,
    ) -> ConfigFlowResult:
        """Validate endpoints with live StarPilot Galaxy API and create/update entry."""
        try:
            info = await self._async_probe(
                self._pending_data, validate_fallback=validate_fallback
            )
        except StarPilotAuthError:
            errors["base"] = "invalid_auth"
        except StarPilotEndpointMismatchError:
            errors["base"] = "endpoint_mismatch"
        except StarPilotConnectionError as err:
            if "Fallback endpoint" in str(err):
                errors["base"] = "fallback_cannot_connect"
            else:
                errors["base"] = "cannot_connect"
        except StarPilotError:
            errors["base"] = "cannot_connect"
        except ValueError:
            errors["base"] = "invalid_host"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error validating StarPilot connection")
            errors["base"] = "unknown"

        if errors:
            if step_id == "firestar":
                return self.async_show_form(
                    step_id="firestar",
                    data_schema=self._firestar_schema(),
                    errors=errors,
                    description_placeholders={"firestar_example": DEFAULT_FIRESTAR_URL},
                )
            if step_id == "local":
                return self.async_show_form(
                    step_id="local",
                    data_schema=self._local_schema(),
                    errors=errors,
                    description_placeholders={"local_example": DEFAULT_LOCAL_HOST},
                )
            if step_id == "tailscale":
                return self.async_show_form(
                    step_id="tailscale",
                    data_schema=self._tailscale_schema(),
                    errors=errors,
                )
            return self.async_show_form(
                step_id="fallback",
                data_schema=self._fallback_schema(),
                errors=errors,
            )

        if self._pending_data.get(CONF_CONNECTION_MODE) == CONN_ZEROG:
            chosen_name = str(self._pending_data.get(CONF_DEVICE_NAME) or "").strip()
            device_name = (
                chosen_name
                if chosen_name and chosen_name != DEFAULT_NAME
                else info.get("device_name") or chosen_name or DEFAULT_NAME
            )
        else:
            device_name = (
                info.get("device_name")
                or self._pending_data.get(CONF_DEVICE_NAME)
                or DEFAULT_NAME
            )
        self._pending_data[CONF_DEVICE_NAME] = device_name
        clean_data = _prune_unused_endpoint_keys(self._pending_data)

        if self._reconfigure_entry is not None:
            if self._entry_with_unique_id_exists(
                info["unique_id"],
                exclude_entry_id=self._reconfigure_entry.entry_id,
            ):
                if self._created_cloudhook_wid:
                    await async_delete_cloudhook(self.hass, self._created_cloudhook_wid)
                    self._created_cloudhook_wid = None
                return self.async_abort(reason="already_configured")
            # If reconfiguring away from ZeroG, delete any previously created cloudhook.
            old_wid = self._reconfigure_entry.data.get(CONF_WEBHOOK_ID)
            if old_wid and clean_data.get(CONF_CONNECTION_MODE) != CONN_ZEROG:
                await async_delete_cloudhook(self.hass, old_wid)
            self._created_cloudhook_wid = None
            return self.async_update_reload_and_abort(
                self._reconfigure_entry,
                title=device_name,
                data=clean_data,
            )

        if self._entry_with_unique_id_exists(info["unique_id"]):
            if self._created_cloudhook_wid:
                await async_delete_cloudhook(self.hass, self._created_cloudhook_wid)
                self._created_cloudhook_wid = None
            return self.async_abort(reason="already_configured")
        await self.async_set_unique_id(info["unique_id"])
        self._abort_if_unique_id_configured()
        self._created_cloudhook_wid = None
        return self.async_create_entry(title=device_name, data=clean_data)

    async def async_remove(self) -> None:
        """Delete any newly created cloudhook if the user abandons the config flow."""
        if self._created_cloudhook_wid:
            await async_delete_cloudhook(self.hass, self._created_cloudhook_wid)
            self._created_cloudhook_wid = None

    def _firestar_schema(self) -> vol.Schema:
        # Pre-fill https://galaxy.firestar.link/ and use TEXT input so pasting a bare slug also works.
        # Never pre-fill the password field on error re-renders.
        return vol.Schema(
            {
                vol.Required(
                    CONF_FIRESTAR_URL,
                    default=self._pending_data.get(
                        CONF_FIRESTAR_URL, DEFAULT_FIRESTAR_URL
                    ),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_FIRESTAR),
            }
        )

    def _local_schema(self) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(
                    CONF_HOST,
                    default=self._pending_data.get(CONF_HOST, DEFAULT_LOCAL_HOST),
                ): TextSelector(),
                vol.Required(
                    CONF_PORT,
                    default=int(self._pending_data.get(CONF_PORT, DEFAULT_LOCAL_PORT)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(CONF_PASSWORD, default=""): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_LOCAL),
            }
        )

    def _tailscale_schema(self) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(
                    CONF_HOST, default=self._pending_data.get(CONF_HOST, "")
                ): TextSelector(),
                vol.Required(
                    CONF_PORT,
                    default=int(self._pending_data.get(CONF_PORT, DEFAULT_LOCAL_PORT)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(CONF_PASSWORD): TextSelector(
                    TextSelectorConfig(type=TextSelectorType.PASSWORD)
                ),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_TAILSCALE),
            }
        )

    def _fallback_schema(self) -> vol.Schema:
        fb_mode = self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE)
        is_zerog = self._pending_data.get(CONF_CONNECTION_MODE) == CONN_ZEROG
        # Always keep the password field visible on fallback when primary did not supply one
        # (including ZeroG mode, passwordless LAN, or after a mistyped fallback password).
        needs_password = fb_mode in (CONN_FIRESTAR, CONN_TAILSCALE) and (
            is_zerog or not self._primary_supplied_password
        )
        optional_local_password = (
            is_zerog and fb_mode == CONN_LOCAL and not self._primary_supplied_password
        )
        fields: dict[Any, Any] = {}
        if fb_mode == CONN_FIRESTAR:
            fields[
                vol.Required(
                    CONF_FALLBACK_FIRESTAR_URL,
                    default=self._pending_data.get(
                        CONF_FALLBACK_FIRESTAR_URL, DEFAULT_FIRESTAR_URL
                    ),
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT))
        else:
            default_host = DEFAULT_LOCAL_HOST if fb_mode == CONN_LOCAL else ""
            fields[
                vol.Required(
                    CONF_FALLBACK_HOST,
                    default=self._pending_data.get(CONF_FALLBACK_HOST, default_host),
                )
            ] = TextSelector()
            fields[
                vol.Required(
                    CONF_FALLBACK_PORT,
                    default=int(
                        self._pending_data.get(CONF_FALLBACK_PORT, DEFAULT_LOCAL_PORT)
                    ),
                )
            ] = NumberSelector(
                NumberSelectorConfig(
                    min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                )
            )
        if needs_password:
            fields[vol.Required(CONF_PASSWORD)] = TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            )
        elif optional_local_password:
            fields[vol.Optional(CONF_PASSWORD, default="")] = TextSelector(
                TextSelectorConfig(type=TextSelectorType.PASSWORD)
            )
        return vol.Schema(fields)


class StarPilotOptionsFlow(OptionsFlowWithReload):
    """Handle battery-safe polling and Sentry options with automatic entry reload."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage polling intervals, 12V battery protection, and geocoding settings."""
        errors: dict[str, str] = {}
        if user_input is not None:
            cleaned = dict(user_input)
            if CONF_GEOCODER_URL in cleaned:
                try:
                    cleaned[CONF_GEOCODER_URL] = validate_geocoder_url(
                        str(cleaned[CONF_GEOCODER_URL] or "")
                    )
                except ValueError:
                    errors[CONF_GEOCODER_URL] = "invalid_geocoder_url"
            if not errors:
                return self.async_create_entry(title="", data=cleaned)

        opts = self.config_entry.options
        is_pure_zerog = (
            self.config_entry.data.get(CONF_CONNECTION_MODE) == CONN_ZEROG
            and self.config_entry.data.get(CONF_FALLBACK_MODE, FALLBACK_NONE) == FALLBACK_NONE
        )
        fields: dict[Any, Any] = {}
        if not is_pure_zerog:
            fields.update(
                {
                    vol.Required(
                        CONF_ACTIVE_SCAN_INTERVAL,
                        default=int(
                            opts.get(
                                CONF_ACTIVE_SCAN_INTERVAL, DEFAULT_ACTIVE_SCAN_INTERVAL
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=10,
                            max=600,
                            step=5,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_HEAVY_SCAN_INTERVAL,
                        default=int(
                            opts.get(CONF_HEAVY_SCAN_INTERVAL, DEFAULT_HEAVY_SCAN_INTERVAL)
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=60,
                            max=3600,
                            step=30,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_PARKED_POLL_MODE,
                        default=str(
                            opts.get(CONF_PARKED_POLL_MODE, DEFAULT_PARKED_POLL_MODE)
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(
                                    value=PARKED_MODE_HEARTBEAT_ONLY,
                                    label="Battery-safe heartbeat (12V + Sentry only while parked)",
                                ),
                                SelectOptionDict(
                                    value=PARKED_MODE_PAUSE,
                                    label="Pause polling while parked (post-drive sync + 30m 12V safety check)",
                                ),
                                SelectOptionDict(
                                    value=PARKED_MODE_NORMAL,
                                    label="Normal full polling while parked",
                                ),
                            ],
                            mode=SelectSelectorMode.DROPDOWN,
                        )
                    ),
                    vol.Required(
                        CONF_PARKED_SCAN_INTERVAL,
                        default=int(
                            opts.get(
                                CONF_PARKED_SCAN_INTERVAL, DEFAULT_PARKED_SCAN_INTERVAL
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=60,
                            max=3600,
                            step=60,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_OFFLINE_SCAN_INTERVAL,
                        default=int(
                            opts.get(
                                CONF_OFFLINE_SCAN_INTERVAL, DEFAULT_OFFLINE_SCAN_INTERVAL
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=30,
                            max=1800,
                            step=30,
                            unit_of_measurement="s",
                            mode=NumberSelectorMode.BOX,
                        )
                    ),
                    vol.Required(
                        CONF_ENABLE_SENTRY_POLLING,
                        default=bool(
                            opts.get(
                                CONF_ENABLE_SENTRY_POLLING, DEFAULT_ENABLE_SENTRY_POLLING
                            )
                        ),
                    ): BooleanSelector(),
                }
            )
        fields.update(
            {
                vol.Required(
                    CONF_LOW_VOLTAGE_THRESHOLD,
                    default=float(
                        opts.get(
                            CONF_LOW_VOLTAGE_THRESHOLD, DEFAULT_LOW_VOLTAGE_THRESHOLD
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=10.5,
                        max=13.5,
                        step=0.1,
                        unit_of_measurement="V",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_ARRIVAL_LEAD_MINUTES,
                    default=int(
                        opts.get(
                            CONF_ARRIVAL_LEAD_MINUTES, DEFAULT_ARRIVAL_LEAD_MINUTES
                        )
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1,
                        max=30,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Required(
                    CONF_SHOW_SIDEBAR_DASHBOARD,
                    default=bool(
                        opts.get(
                            CONF_SHOW_SIDEBAR_DASHBOARD, DEFAULT_SHOW_SIDEBAR_DASHBOARD
                        )
                    ),
                ): BooleanSelector(),
                vol.Optional(
                    CONF_GEOCODER_URL,
                    default=str(opts.get(CONF_GEOCODER_URL, DEFAULT_GEOCODER_URL)),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.TEXT)),
                vol.Required(
                    CONF_GEOCODER_PROXIMITY_BIAS,
                    default=bool(
                        opts.get(
                            CONF_GEOCODER_PROXIMITY_BIAS,
                            DEFAULT_GEOCODER_PROXIMITY_BIAS,
                        )
                    ),
                ): BooleanSelector(),
            }
        )
        schema = vol.Schema(fields)
        return self.async_show_form(
            step_id="init", data_schema=schema, errors=errors
        )
