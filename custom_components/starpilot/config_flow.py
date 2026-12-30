"""Config flow and options flow for the StarPilot integration."""

from __future__ import annotations

from collections.abc import Mapping
import logging
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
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
    StarPilotGalaxyClient,
)
from .const import (
    CONF_ACTIVE_SCAN_INTERVAL,
    CONF_CONNECTION_MODE,
    CONF_DEVICE_NAME,
    CONF_ENABLE_SENTRY_POLLING,
    CONF_FALLBACK_FIRESTAR_URL,
    CONF_FALLBACK_HOST,
    CONF_FALLBACK_MODE,
    CONF_FALLBACK_PORT,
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
    DEFAULT_ACTIVE_SCAN_INTERVAL,
    DEFAULT_ENABLE_SENTRY_POLLING,
    DEFAULT_HEAVY_SCAN_INTERVAL,
    DEFAULT_LOCAL_HOST,
    DEFAULT_LOCAL_PORT,
    DEFAULT_LOW_VOLTAGE_THRESHOLD,
    DEFAULT_NAME,
    DEFAULT_OFFLINE_SCAN_INTERVAL,
    DEFAULT_PARKED_POLL_MODE,
    DEFAULT_PARKED_SCAN_INTERVAL,
    DOMAIN,
    FALLBACK_NONE,
    PARKED_MODE_HEARTBEAT_ONLY,
    PARKED_MODE_NORMAL,
    PARKED_MODE_PAUSE,
)

_LOGGER = logging.getLogger(__name__)


def build_endpoints_from_data(data: Mapping[str, Any]) -> list[GalaxyEndpoint]:
    """Construct primary and optional fallback GalaxyEndpoint objects from config data."""
    endpoints: list[GalaxyEndpoint] = []

    mode = data[CONF_CONNECTION_MODE]
    if mode == CONN_FIRESTAR:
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
    options = [SelectOptionDict(value=FALLBACK_NONE, label="None (single endpoint)")]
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


class StarPilotConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for StarPilot."""

    VERSION = 1

    def __init__(self) -> None:
        self._pending_data: dict[str, Any] = {}
        self._discovered_host: str | None = None
        self._discovered_port: int = DEFAULT_LOCAL_PORT
        self._reauth_entry: ConfigEntry | None = None
        self._reconfigure_entry: ConfigEntry | None = None

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        """Return the options flow handler."""
        return StarPilotOptionsFlow(config_entry)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 1: Choose primary connection mode (Firestar Link recommended)."""
        if user_input is not None:
            mode = user_input[CONF_CONNECTION_MODE]
            self._pending_data = {CONF_CONNECTION_MODE: mode}
            if mode == CONN_FIRESTAR:
                return await self.async_step_firestar()
            if mode == CONN_LOCAL:
                return await self.async_step_local()
            return await self.async_step_tailscale()

        schema = vol.Schema(
            {
                vol.Required(CONF_CONNECTION_MODE, default=CONN_FIRESTAR): SelectSelector(
                    SelectSelectorConfig(
                        options=[
                            SelectOptionDict(
                                value=CONN_FIRESTAR,
                                label="Firestar Link (galaxy.firestar.link) — Recommended",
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

    async def async_step_firestar(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2a: Configure Firestar Link connection."""
        errors: dict[str, str] = {}
        defaults = self._pending_data

        if user_input is not None:
            try:
                ep = GalaxyEndpoint.from_firestar(user_input[CONF_FIRESTAR_URL])
            except ValueError:
                errors[CONF_FIRESTAR_URL] = "invalid_firestar_url"
            else:
                self._pending_data.update(
                    {
                        CONF_CONNECTION_MODE: CONN_FIRESTAR,
                        CONF_FIRESTAR_URL: ep.base_url,
                        CONF_PASSWORD: user_input[CONF_PASSWORD],
                        CONF_FALLBACK_MODE: user_input.get(
                            CONF_FALLBACK_MODE, FALLBACK_NONE
                        ),
                    }
                )
                if self._pending_data[CONF_FALLBACK_MODE] != FALLBACK_NONE:
                    return await self.async_step_fallback()
                return await self._async_validate_and_finish("firestar", errors)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_FIRESTAR_URL,
                    default=defaults.get(CONF_FIRESTAR_URL, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Required(
                    CONF_PASSWORD,
                    default=defaults.get(CONF_PASSWORD, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=defaults.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_FIRESTAR),
            }
        )
        return self.async_show_form(
            step_id="firestar", data_schema=schema, errors=errors
        )

    async def async_step_local(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2b: Configure Local LAN / mDNS connection."""
        errors: dict[str, str] = {}
        defaults = self._pending_data
        default_host = (
            defaults.get(CONF_HOST) or self._discovered_host or DEFAULT_LOCAL_HOST
        )
        default_port = int(defaults.get(CONF_PORT, self._discovered_port))

        if user_input is not None:
            try:
                GalaxyEndpoint.from_local(
                    user_input[CONF_HOST], int(user_input[CONF_PORT])
                )
            except ValueError:
                errors[CONF_HOST] = "invalid_host"
            else:
                self._pending_data.update(
                    {
                        CONF_CONNECTION_MODE: CONN_LOCAL,
                        CONF_HOST: user_input[CONF_HOST].strip(),
                        CONF_PORT: int(user_input[CONF_PORT]),
                        CONF_PASSWORD: user_input.get(CONF_PASSWORD, ""),
                        CONF_FALLBACK_MODE: user_input.get(
                            CONF_FALLBACK_MODE, FALLBACK_NONE
                        ),
                    }
                )
                if self._pending_data[CONF_FALLBACK_MODE] != FALLBACK_NONE:
                    return await self.async_step_fallback()
                return await self._async_validate_and_finish("local", errors)

        schema = vol.Schema(
            {
                vol.Required(CONF_HOST, default=default_host): TextSelector(),
                vol.Required(CONF_PORT, default=default_port): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_PASSWORD,
                    default=defaults.get(CONF_PASSWORD, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=defaults.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_LOCAL),
            }
        )
        return self.async_show_form(step_id="local", data_schema=schema, errors=errors)

    async def async_step_tailscale(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Step 2c: Configure Tailscale IPv4 connection."""
        errors: dict[str, str] = {}
        defaults = self._pending_data

        if user_input is not None:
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
                        CONF_FALLBACK_MODE: user_input.get(
                            CONF_FALLBACK_MODE, FALLBACK_NONE
                        ),
                    }
                )
                if self._pending_data[CONF_FALLBACK_MODE] != FALLBACK_NONE:
                    return await self.async_step_fallback()
                return await self._async_validate_and_finish("tailscale", errors)

        schema = vol.Schema(
            {
                vol.Required(
                    CONF_HOST, default=defaults.get(CONF_HOST, "")
                ): TextSelector(),
                vol.Required(
                    CONF_PORT,
                    default=int(defaults.get(CONF_PORT, DEFAULT_LOCAL_PORT)),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Required(
                    CONF_PASSWORD,
                    default=defaults.get(CONF_PASSWORD, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=defaults.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_TAILSCALE),
            }
        )
        return self.async_show_form(
            step_id="tailscale", data_schema=schema, errors=errors
        )

    async def async_step_fallback(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Optional Step 3: Configure secondary fallback endpoint."""
        errors: dict[str, str] = {}
        fb_mode = self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE)

        if user_input is not None:
            try:
                if fb_mode == CONN_FIRESTAR:
                    ep = GalaxyEndpoint.from_firestar(
                        user_input[CONF_FALLBACK_FIRESTAR_URL]
                    )
                    self._pending_data[CONF_FALLBACK_FIRESTAR_URL] = ep.base_url
                elif fb_mode == CONN_LOCAL:
                    GalaxyEndpoint.from_local(
                        user_input[CONF_FALLBACK_HOST],
                        int(user_input[CONF_FALLBACK_PORT]),
                    )
                    self._pending_data[CONF_FALLBACK_HOST] = user_input[
                        CONF_FALLBACK_HOST
                    ].strip()
                    self._pending_data[CONF_FALLBACK_PORT] = int(
                        user_input[CONF_FALLBACK_PORT]
                    )
                elif fb_mode == CONN_TAILSCALE:
                    ep = GalaxyEndpoint.from_tailscale(
                        user_input[CONF_FALLBACK_HOST],
                        int(user_input[CONF_FALLBACK_PORT]),
                    )
                    self._pending_data[CONF_FALLBACK_HOST] = (
                        ep.base_url.removeprefix("http://").split(":", 1)[0]
                    )
                    self._pending_data[CONF_FALLBACK_PORT] = int(
                        user_input[CONF_FALLBACK_PORT]
                    )
            except ValueError:
                if fb_mode == CONN_FIRESTAR:
                    errors[CONF_FALLBACK_FIRESTAR_URL] = "invalid_firestar_url"
                elif fb_mode == CONN_TAILSCALE:
                    errors[CONF_FALLBACK_HOST] = "invalid_tailscale_ip"
                else:
                    errors[CONF_FALLBACK_HOST] = "invalid_host"
            else:
                return await self._async_validate_and_finish("fallback", errors)

        if fb_mode == CONN_FIRESTAR:
            schema = vol.Schema(
                {
                    vol.Required(
                        CONF_FALLBACK_FIRESTAR_URL,
                        default=self._pending_data.get(CONF_FALLBACK_FIRESTAR_URL, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
                }
            )
        else:
            default_host = (
                DEFAULT_LOCAL_HOST if fb_mode == CONN_LOCAL else ""
            )
            schema = vol.Schema(
                {
                    vol.Required(
                        CONF_FALLBACK_HOST,
                        default=self._pending_data.get(
                            CONF_FALLBACK_HOST, default_host
                        ),
                    ): TextSelector(),
                    vol.Required(
                        CONF_FALLBACK_PORT,
                        default=int(
                            self._pending_data.get(
                                CONF_FALLBACK_PORT, DEFAULT_LOCAL_PORT
                            )
                        ),
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                        )
                    ),
                }
            )
        return self.async_show_form(
            step_id="fallback", data_schema=schema, errors=errors
        )

    async def async_step_zeroconf(self, discovery_info: Any) -> ConfigFlowResult:
        """Handle mDNS/Zeroconf discovery of galaxy.local on the home LAN."""
        host = getattr(discovery_info, "hostname", "") or getattr(
            discovery_info, "host", ""
        )
        host = host.rstrip(".")
        port = int(getattr(discovery_info, "port", DEFAULT_LOCAL_PORT) or DEFAULT_LOCAL_PORT)
        if not host:
            return self.async_abort(reason="cannot_connect")

        await self.async_set_unique_id(f"starpilot_http://{host}:{port}")
        self._abort_if_unique_id_configured()

        self._discovered_host = host
        self._discovered_port = port
        self._pending_data = {
            CONF_CONNECTION_MODE: CONN_LOCAL,
            CONF_HOST: host,
            CONF_PORT: port,
        }
        self.context["title_placeholders"] = {"name": host}
        return await self.async_step_local()

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle reauthentication when Galaxy password or Firestar pairing changes."""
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
        is_firestar = self._pending_data.get(CONF_CONNECTION_MODE) == CONN_FIRESTAR

        if user_input is not None:
            updated = dict(self._pending_data)
            updated[CONF_PASSWORD] = user_input[CONF_PASSWORD]
            if is_firestar and CONF_FIRESTAR_URL in user_input:
                try:
                    ep = GalaxyEndpoint.from_firestar(user_input[CONF_FIRESTAR_URL])
                    updated[CONF_FIRESTAR_URL] = ep.base_url
                except ValueError:
                    errors[CONF_FIRESTAR_URL] = "invalid_firestar_url"

            if not errors:
                try:
                    endpoints = build_endpoints_from_data(updated)
                    client = StarPilotGalaxyClient(
                        async_get_clientsession(self.hass),
                        endpoints,
                        password=updated.get(CONF_PASSWORD, ""),
                    )
                    await client.async_validate_connection()
                except StarPilotAuthError:
                    errors["base"] = "invalid_auth"
                except StarPilotConnectionError:
                    errors["base"] = "cannot_connect"
                except Exception:  # noqa: BLE001
                    _LOGGER.exception("Unexpected error during StarPilot reauth")
                    errors["base"] = "unknown"
                else:
                    return self.async_update_reload_and_abort(
                        self._reauth_entry, data=updated
                    )

        fields: dict[Any, Any] = {}
        if is_firestar:
            fields[
                vol.Required(
                    CONF_FIRESTAR_URL,
                    default=self._pending_data.get(CONF_FIRESTAR_URL, ""),
                )
            ] = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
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
        self._reconfigure_entry = self.hass.config_entries.async_get_entry(
            self.context["entry_id"]
        )
        assert self._reconfigure_entry is not None
        self._pending_data = dict(self._reconfigure_entry.data)
        return await self.async_step_user()

    async def _async_validate_and_finish(
        self, step_id: str, errors: dict[str, str]
    ) -> ConfigFlowResult:
        """Validate endpoints with live StarPilot Galaxy API and create/update entry."""
        try:
            endpoints = build_endpoints_from_data(self._pending_data)
            client = StarPilotGalaxyClient(
                async_get_clientsession(self.hass),
                endpoints,
                password=self._pending_data.get(CONF_PASSWORD, ""),
            )
            info = await client.async_validate_connection()
        except StarPilotAuthError:
            errors["base"] = "invalid_auth"
        except StarPilotConnectionError:
            errors["base"] = "cannot_connect"
        except ValueError:
            errors["base"] = "invalid_host"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error validating StarPilot connection")
            errors["base"] = "unknown"

        if errors:
            # Re-render the calling step with errors attached.
            if step_id == "firestar":
                return self.async_show_form(
                    step_id="firestar",
                    data_schema=self._firestar_schema(),
                    errors=errors,
                )
            if step_id == "local":
                return self.async_show_form(
                    step_id="local",
                    data_schema=self._local_schema(),
                    errors=errors,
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

        device_name = info.get("device_name") or DEFAULT_NAME
        self._pending_data[CONF_DEVICE_NAME] = device_name

        if self._reconfigure_entry is not None:
            return self.async_update_reload_and_abort(
                self._reconfigure_entry,
                title=device_name,
                data=self._pending_data,
            )

        await self.async_set_unique_id(info["unique_id"])
        self._abort_if_unique_id_configured()
        return self.async_create_entry(title=device_name, data=self._pending_data)

    def _firestar_schema(self) -> vol.Schema:
        return vol.Schema(
            {
                vol.Required(
                    CONF_FIRESTAR_URL,
                    default=self._pending_data.get(CONF_FIRESTAR_URL, ""),
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL)),
                vol.Required(
                    CONF_PASSWORD, default=self._pending_data.get(CONF_PASSWORD, "")
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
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
                vol.Optional(
                    CONF_PASSWORD, default=self._pending_data.get(CONF_PASSWORD, "")
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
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
                vol.Required(
                    CONF_PASSWORD, default=self._pending_data.get(CONF_PASSWORD, "")
                ): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD)),
                vol.Optional(
                    CONF_FALLBACK_MODE,
                    default=self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE),
                ): _fallback_selector(CONN_TAILSCALE),
            }
        )

    def _fallback_schema(self) -> vol.Schema:
        fb_mode = self._pending_data.get(CONF_FALLBACK_MODE, FALLBACK_NONE)
        if fb_mode == CONN_FIRESTAR:
            return vol.Schema(
                {
                    vol.Required(
                        CONF_FALLBACK_FIRESTAR_URL,
                        default=self._pending_data.get(CONF_FALLBACK_FIRESTAR_URL, ""),
                    ): TextSelector(TextSelectorConfig(type=TextSelectorType.URL))
                }
            )
        return vol.Schema(
            {
                vol.Required(
                    CONF_FALLBACK_HOST,
                    default=self._pending_data.get(CONF_FALLBACK_HOST, ""),
                ): TextSelector(),
                vol.Required(
                    CONF_FALLBACK_PORT,
                    default=int(
                        self._pending_data.get(CONF_FALLBACK_PORT, DEFAULT_LOCAL_PORT)
                    ),
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=1, max=65535, step=1, mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )


class StarPilotOptionsFlow(OptionsFlow):
    """Handle battery-safe polling and Sentry options for StarPilot."""

    def __init__(self, config_entry: ConfigEntry) -> None:
        self._entry = config_entry

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage polling intervals and 12V battery protection settings."""
        if user_input is not None:
            return self.async_create_entry(title="", data=user_input)

        opts = self._entry.options
        schema = vol.Schema(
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
                                label="Pause polling while parked (1 post-drive sync, then minimal probe)",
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
                    CONF_ENABLE_SENTRY_POLLING,
                    default=bool(
                        opts.get(
                            CONF_ENABLE_SENTRY_POLLING, DEFAULT_ENABLE_SENTRY_POLLING
                        )
                    ),
                ): BooleanSelector(),
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)
