"""Async HTTP client for StarPilot's Galaxy API (Firestar Link, Local LAN, Tailscale)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from http.cookies import SimpleCookie
from ipaddress import IPv4Address, ip_address
import logging
import re
from typing import Any
from urllib.parse import urlencode, urlsplit

import aiohttp

from .const import (
    CAMERAS,
    CAMERA_REQUEST_TIMEOUT,
    CONN_FIRESTAR,
    CONN_LOCAL,
    CONN_TAILSCALE,
    DEFAULT_LOCAL_PORT,
    DEFAULT_REQUEST_TIMEOUT,
    FIRESTAR_BASE_ORIGIN,
)

_LOGGER = logging.getLogger(__name__)

FIRESTAR_SLUG_RE = re.compile(r"^[A-Za-z0-9]{16}$")


class StarPilotError(Exception):
    """Base exception for StarPilot Galaxy API errors."""


class StarPilotConnectionError(StarPilotError):
    """Raised when the StarPilot device is offline or unreachable."""


class StarPilotAuthError(StarPilotError):
    """Raised when authentication with Galaxy fails."""


class StarPilotActionError(StarPilotError):
    """Raised when a device action is rejected (e.g., vehicle not parked)."""


def normalize_firestar_slug(raw: str) -> str:
    """Extract and validate the 16-character slug from a Firestar Link URL or bare slug."""
    cleaned = raw.strip().rstrip("/")
    if FIRESTAR_SLUG_RE.fullmatch(cleaned):
        return cleaned

    parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    if parsed.hostname != "galaxy.firestar.link":
        raise ValueError("Enter a valid galaxy.firestar.link URL or 16-character slug")

    parts = [part for part in parsed.path.split("/") if part]
    if not parts or not FIRESTAR_SLUG_RE.fullmatch(parts[0]):
        raise ValueError("Invalid 16-character Firestar Link slug")
    return parts[0]


def validate_tailscale_ipv4(raw: str) -> str:
    """Validate that a Tailscale host is a literal IPv4 address.

    StarPilot's Galaxy HTTP server validates the Host header against the local
    socket IPv4 address, so Tailscale connections must use the IPv4 literal.
    """
    cleaned = raw.strip()
    if "://" in cleaned:
        parsed = urlsplit(cleaned)
        cleaned = parsed.hostname or ""
    elif ":" in cleaned:
        cleaned = cleaned.split(":", 1)[0]

    try:
        addr = ip_address(cleaned)
    except ValueError as err:
        raise ValueError("Enter a literal Tailscale IPv4 address (e.g., 100.x.y.z)") from err

    if not isinstance(addr, IPv4Address) or addr.is_unspecified:
        raise ValueError("Enter a literal Tailscale IPv4 address (e.g., 100.x.y.z)")
    return str(addr)


def normalize_local_host(raw: str) -> str:
    """Normalize a local LAN hostname or IP address."""
    cleaned = raw.strip()
    if "://" in cleaned:
        parsed = urlsplit(cleaned)
        cleaned = parsed.hostname or ""
    elif ":" in cleaned:
        cleaned = cleaned.split(":", 1)[0]
    cleaned = cleaned.strip().rstrip("/")
    if not cleaned:
        raise ValueError("Enter a local hostname (e.g., galaxy.local) or IP address")
    return cleaned


@dataclass(frozen=True)
class GalaxyEndpoint:
    """Normalized connection endpoint for a StarPilot Galaxy instance."""

    mode: str
    base_url: str
    origin: str
    slug: str | None = None

    @classmethod
    def from_firestar(cls, url_or_slug: str) -> GalaxyEndpoint:
        """Create an endpoint for Firestar Link remote gateway."""
        slug = normalize_firestar_slug(url_or_slug)
        return cls(
            mode=CONN_FIRESTAR,
            base_url=f"{FIRESTAR_BASE_ORIGIN}/{slug}",
            origin=FIRESTAR_BASE_ORIGIN,
            slug=slug,
        )

    @classmethod
    def from_local(cls, host: str, port: int = DEFAULT_LOCAL_PORT) -> GalaxyEndpoint:
        """Create an endpoint for local LAN or mDNS access."""
        norm_host = normalize_local_host(host)
        if port == 80:
            base = f"http://{norm_host}"
        else:
            base = f"http://{norm_host}:{port}"
        return cls(mode=CONN_LOCAL, base_url=base, origin=base)

    @classmethod
    def from_tailscale(cls, ip_str: str, port: int = DEFAULT_LOCAL_PORT) -> GalaxyEndpoint:
        """Create an endpoint for Tailscale IPv4 access."""
        norm_ip = validate_tailscale_ipv4(ip_str)
        base = f"http://{norm_ip}:{port}"
        return cls(mode=CONN_TAILSCALE, base_url=base, origin=base)


class StarPilotGalaxyClient:
    """Async client for StarPilot's Galaxy HTTP API with automatic fallback and auth."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        endpoints: list[GalaxyEndpoint],
        password: str = "",
        request_timeout: float = DEFAULT_REQUEST_TIMEOUT,
    ) -> None:
        if not endpoints:
            raise ValueError("At least one Galaxy endpoint is required")
        self._session = session
        self._endpoints = list(endpoints)
        self._password = password
        self._timeout = request_timeout
        self._cookies: dict[str, str] = {}
        self._auth_locks: dict[str, asyncio.Lock] = {
            ep.base_url: asyncio.Lock() for ep in self._endpoints
        }
        self._active_endpoint: GalaxyEndpoint = self._endpoints[0]

    @property
    def active_endpoint(self) -> GalaxyEndpoint:
        """Return the currently active endpoint."""
        return self._active_endpoint

    @property
    def endpoints(self) -> list[GalaxyEndpoint]:
        """Return configured endpoints."""
        return list(self._endpoints)

    def _ordered_endpoints(self) -> list[GalaxyEndpoint]:
        """Try the last working endpoint first, then fall back to others."""
        if len(self._endpoints) == 1:
            return self._endpoints
        others = [ep for ep in self._endpoints if ep != self._active_endpoint]
        return [self._active_endpoint, *others]

    def _extract_session_cookie(self, response: aiohttp.ClientResponse) -> str | None:
        """Extract galaxy_session cookie from response headers or cookies."""
        if "galaxy_session" in response.cookies:
            value = response.cookies["galaxy_session"].value
            if value:
                return value

        for header_val in response.headers.getall("Set-Cookie", ()):
            parsed: SimpleCookie[str] = SimpleCookie()
            parsed.load(header_val)
            if "galaxy_session" in parsed and parsed["galaxy_session"].value:
                return parsed["galaxy_session"].value
        return None

    async def _authenticate(self, endpoint: GalaxyEndpoint) -> None:
        """Authenticate against the specified endpoint and store its session cookie."""
        lock = self._auth_locks[endpoint.base_url]
        async with lock:
            if endpoint.mode == CONN_FIRESTAR:
                await self._authenticate_firestar(endpoint)
            else:
                await self._authenticate_direct(endpoint)

    async def _authenticate_firestar(self, endpoint: GalaxyEndpoint) -> None:
        """Authenticate via galaxy.firestar.link's gateway form endpoint."""
        if not self._password:
            raise StarPilotAuthError("Password is required for Firestar Link access")

        auth_url = f"{endpoint.origin}/_gateway/devices/auth"
        headers = {
            "Origin": endpoint.origin,
            "Referer": f"{endpoint.base_url}/",
            "Content-Type": "application/x-www-form-urlencoded",
        }
        body = urlencode({"password": self._password})
        timeout = aiohttp.ClientTimeout(total=self._timeout)

        try:
            async with self._session.post(
                auth_url,
                data=body,
                headers=headers,
                allow_redirects=False,
                timeout=timeout,
            ) as resp:
                cookie = self._extract_session_cookie(resp)
                if resp.status in (502, 503, 504):
                    raise StarPilotConnectionError(
                        f"Device offline via Firestar Link (HTTP {resp.status})"
                    )
                if cookie:
                    self._cookies[endpoint.base_url] = cookie
                    return
                if resp.status in (401, 403):
                    raise StarPilotAuthError("Invalid Galaxy password for Firestar Link")
                # Gateway returns 200 with HTML error on wrong password or 302 with cookie on success.
                if resp.status == 200:
                    raise StarPilotAuthError("Invalid Galaxy password for Firestar Link")
                raise StarPilotConnectionError(
                    f"Unexpected Firestar Link auth response: HTTP {resp.status}"
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StarPilotConnectionError(
                f"Unable to reach Firestar Link gateway: {err}"
            ) from err

    async def _authenticate_direct(self, endpoint: GalaxyEndpoint) -> None:
        """Authenticate directly with Galaxy on LAN or Tailscale."""
        if not self._password:
            # On RFC1918 LAN without a configured password, GET /api/auth/session
            # issues a loopback/local session cookie automatically if permitted.
            if endpoint.mode == CONN_TAILSCALE:
                raise StarPilotAuthError("Password is required for Tailscale access")
            session_url = f"{endpoint.base_url}/api/auth/session"
            timeout = aiohttp.ClientTimeout(total=self._timeout)
            try:
                async with self._session.get(session_url, timeout=timeout) as resp:
                    cookie = self._extract_session_cookie(resp)
                    if cookie:
                        self._cookies[endpoint.base_url] = cookie
                        return
                    if resp.status == 200:
                        data = await resp.json(content_type=None)
                        if isinstance(data, dict) and data.get("authenticated"):
                            return
                    if resp.status in (401, 403):
                        raise StarPilotAuthError(
                            "Galaxy requires a password on this device"
                        )
                    raise StarPilotAuthError(
                        "Galaxy requires a password; configure one in the integration"
                    )
            except (aiohttp.ClientError, TimeoutError) as err:
                raise StarPilotConnectionError(
                    f"Unable to reach Galaxy at {endpoint.base_url}: {err}"
                ) from err

        login_url = f"{endpoint.base_url}/api/auth/login"
        headers = {
            "Origin": endpoint.origin,
            "Content-Type": "application/json",
        }
        timeout = aiohttp.ClientTimeout(total=self._timeout)
        try:
            async with self._session.post(
                login_url,
                json={"password": self._password},
                headers=headers,
                timeout=timeout,
            ) as resp:
                cookie = self._extract_session_cookie(resp)
                if resp.status == 200 and cookie:
                    self._cookies[endpoint.base_url] = cookie
                    return
                if resp.status == 200:
                    # Cookie may be stored in session jar if present.
                    return
                if resp.status in (401, 403):
                    raise StarPilotAuthError("Invalid Galaxy password")
                if resp.status == 503:
                    raise StarPilotAuthError(
                        "Local Galaxy password authentication is not configured on device"
                    )
                if resp.status in (502, 504):
                    raise StarPilotConnectionError(f"Galaxy unavailable (HTTP {resp.status})")
                raise StarPilotConnectionError(
                    f"Unexpected login status from {endpoint.base_url}: HTTP {resp.status}"
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StarPilotConnectionError(
                f"Unable to reach Galaxy at {endpoint.base_url}: {err}"
            ) from err

    async def _request_endpoint(
        self,
        endpoint: GalaxyEndpoint,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        expect_bytes: bool = False,
        timeout_seconds: float | None = None,
        allow_reauth: bool = True,
    ) -> Any:
        """Perform a single authenticated HTTP request against one endpoint."""
        if endpoint.base_url not in self._cookies and (
            self._password or endpoint.mode == CONN_FIRESTAR
        ):
            await self._authenticate(endpoint)

        url = f"{endpoint.base_url}{path}"
        headers: dict[str, str] = {"Accept": "application/json" if not expect_bytes else "*/*"}
        if method != "GET":
            headers["Origin"] = endpoint.origin
            headers["Referer"] = f"{endpoint.base_url}/"
            if json_body is not None:
                headers["Content-Type"] = "application/json"

        cookie_val = self._cookies.get(endpoint.base_url)
        if cookie_val:
            headers["Cookie"] = f"galaxy_session={cookie_val}"

        timeout = aiohttp.ClientTimeout(total=timeout_seconds or self._timeout)
        try:
            async with self._session.request(
                method,
                url,
                params=params,
                json=json_body,
                headers=headers,
                allow_redirects=False,
                timeout=timeout,
            ) as resp:
                if resp.status in (302, 303, 307, 401):
                    if allow_reauth:
                        self._cookies.pop(endpoint.base_url, None)
                        await self._authenticate(endpoint)
                        return await self._request_endpoint(
                            endpoint,
                            method,
                            path,
                            params=params,
                            json_body=json_body,
                            expect_bytes=expect_bytes,
                            timeout_seconds=timeout_seconds,
                            allow_reauth=False,
                        )
                    raise StarPilotAuthError("Galaxy session rejected or expired")

                if resp.status == 403:
                    raise StarPilotAuthError("Forbidden by Galaxy server")

                if resp.status in (502, 503, 504):
                    err_text = await self._safe_error_message(resp)
                    raise StarPilotConnectionError(
                        err_text or f"Galaxy unavailable (HTTP {resp.status})"
                    )

                if resp.status in (400, 404, 405, 409):
                    err_text = await self._safe_error_message(resp)
                    raise StarPilotActionError(
                        err_text or f"Galaxy rejected request (HTTP {resp.status})"
                    )

                if resp.status >= 400:
                    err_text = await self._safe_error_message(resp)
                    raise StarPilotError(err_text or f"HTTP {resp.status}")

                new_cookie = self._extract_session_cookie(resp)
                if new_cookie:
                    self._cookies[endpoint.base_url] = new_cookie

                if expect_bytes:
                    return await resp.read()

                content_type = resp.headers.get("Content-Type", "")
                if "text/html" in content_type.lower():
                    # Firestar Link gateway renders login HTML with 200 when unauthenticated.
                    if allow_reauth and endpoint.mode == CONN_FIRESTAR:
                        self._cookies.pop(endpoint.base_url, None)
                        await self._authenticate(endpoint)
                        return await self._request_endpoint(
                            endpoint,
                            method,
                            path,
                            params=params,
                            json_body=json_body,
                            expect_bytes=expect_bytes,
                            timeout_seconds=timeout_seconds,
                            allow_reauth=False,
                        )
                    raise StarPilotAuthError("Galaxy gateway requires sign-in")

                return await resp.json(content_type=None)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StarPilotConnectionError(
                f"Connection failed to {endpoint.base_url}{path}: {err}"
            ) from err

    @staticmethod
    async def _safe_error_message(resp: aiohttp.ClientResponse) -> str:
        """Extract JSON error message if present without raising."""
        try:
            data = await resp.json(content_type=None)
            if isinstance(data, dict) and isinstance(data.get("error"), str):
                return data["error"]
        except Exception:  # noqa: BLE001
            pass
        return ""

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        expect_bytes: bool = False,
        timeout_seconds: float | None = None,
    ) -> Any:
        """Try active endpoint first, falling back to secondary endpoint on connection failure."""
        last_conn_err: StarPilotConnectionError | None = None
        for endpoint in self._ordered_endpoints():
            try:
                result = await self._request_endpoint(
                    endpoint,
                    method,
                    path,
                    params=params,
                    json_body=json_body,
                    expect_bytes=expect_bytes,
                    timeout_seconds=timeout_seconds,
                )
                self._active_endpoint = endpoint
                return result
            except StarPilotConnectionError as err:
                _LOGGER.debug(
                    "StarPilot endpoint %s (%s) unreachable for %s: %s",
                    endpoint.mode,
                    endpoint.base_url,
                    path,
                    err,
                )
                last_conn_err = err
                continue

        assert last_conn_err is not None
        raise last_conn_err

    # ------------------------------------------------------------------
    # Read endpoints (verified against StarPilotHQ/StarPilot galaxy/server.py)
    # ------------------------------------------------------------------

    async def async_get_device_name(self) -> str:
        """Fetch saved comma display name."""
        data = await self._request("GET", "/api/galaxy/device-name")
        if isinstance(data, dict) and isinstance(data.get("name"), str):
            return data["name"].strip()
        return ""

    async def async_get_galaxy_status(self) -> dict[str, Any]:
        """Fetch Galaxy pairing/tunnel status."""
        data = await self._request("GET", "/api/galaxy/status")
        return data if isinstance(data, dict) else {}

    async def async_get_device_state(self) -> dict[str, Any]:
        """Fetch lightweight vehicle state ('driving', 'standby', 'parked', or None)."""
        data = await self._request("GET", "/api/device/state")
        return data if isinstance(data, dict) else {}

    async def async_get_system_summary(self) -> dict[str, Any]:
        """Fetch Linux/hardware telemetry (voltage, temps, storage, CPU, memory, uptime)."""
        data = await self._request("GET", "/api/system/summary")
        return data if isinstance(data, dict) else {}

    async def async_get_drive_stats(self, timezone: str = "UTC") -> dict[str, Any]:
        """Fetch analyzed local drive statistics and habits."""
        data = await self._request(
            "GET",
            "/api/drives/stats",
            params={"timezone": timezone},
        )
        return data if isinstance(data, dict) else {}

    async def async_get_software_status(self) -> dict[str, Any]:
        """Fetch installed StarPilot/AGNOS version and updater status."""
        data = await self._request("GET", "/api/software/status")
        return data if isinstance(data, dict) else {}

    async def async_get_model_status(self) -> dict[str, Any]:
        """Fetch active driving model status and catalog."""
        data = await self._request("GET", "/api/models/status")
        return data if isinstance(data, dict) else {}

    async def async_get_map_status(self) -> dict[str, Any]:
        """Fetch mapd status and road/GPS readiness."""
        data = await self._request("GET", "/api/maps/status")
        return data if isinstance(data, dict) else {}

    async def async_get_map_operation(self) -> dict[str, Any]:
        """Fetch offline map download/update operation state."""
        data = await self._request("GET", "/api/maps/operation")
        return data if isinstance(data, dict) else {}

    async def async_get_navigation_status(self) -> dict[str, Any]:
        """Fetch live GPS location, active navigation destination, and guidance."""
        data = await self._request("GET", "/api/navigation/status")
        return data if isinstance(data, dict) else {}

    async def async_get_sentry_events(self) -> dict[str, Any]:
        """Fetch Sentry Mode event metadata inventory."""
        data = await self._request("GET", "/api/sentry/events")
        return data if isinstance(data, dict) else {}

    async def async_get_sentry_notifications(self) -> dict[str, Any]:
        """Fetch Sentry Mode notification configuration and alert toggles."""
        data = await self._request("GET", "/api/sentry/notifications")
        return data if isinstance(data, dict) else {}

    async def async_get_sentry_image(self, event_id: str, camera: str) -> bytes:
        """Fetch JPEG bytes for a specific Sentry Mode event photo."""
        return await self._request(
            "GET",
            f"/api/sentry/image/{event_id}/{camera}",
            expect_bytes=True,
        )

    async def async_get_crash_reports(self) -> dict[str, Any]:
        """Fetch crash report inventory summary."""
        data = await self._request("GET", "/api/crash-reports")
        return data if isinstance(data, dict) else {}

    async def async_validate_connection(self) -> dict[str, Any]:
        """Validate connectivity and credentials; return device metadata for config flow."""
        device_name = ""
        galaxy_status: dict[str, Any] = {}
        software_status: dict[str, Any] = {}
        system_summary: dict[str, Any] = {}

        # Probe device-name first to validate auth & reachability
        device_name = await self.async_get_device_name()

        for key, coro in (
            ("galaxy_status", self.async_get_galaxy_status()),
            ("software_status", self.async_get_software_status()),
            ("system_summary", self.async_get_system_summary()),
        ):
            try:
                val = await coro
                if key == "galaxy_status":
                    galaxy_status = val
                elif key == "software_status":
                    software_status = val
                elif key == "system_summary":
                    system_summary = val
            except StarPilotError:
                pass

        # Derive a stable unique identifier: Firestar slug if known, else endpoint base.
        unique_id = self._derive_unique_id(galaxy_status)
        return {
            "device_name": device_name,
            "unique_id": unique_id,
            "galaxy_status": galaxy_status,
            "software_status": software_status,
            "device_type": system_summary.get("deviceType"),
            "active_mode": self._active_endpoint.mode,
        }

    def _derive_unique_id(self, galaxy_status: dict[str, Any]) -> str:
        """Derive a stable unique ID across Firestar Link / LAN / Tailscale."""
        for ep in self._endpoints:
            if ep.slug:
                return f"starpilot_{ep.slug}"

        remote_url = galaxy_status.get("url")
        if isinstance(remote_url, str) and remote_url:
            try:
                return f"starpilot_{normalize_firestar_slug(remote_url)}"
            except ValueError:
                pass

        primary = self._endpoints[0]
        return f"starpilot_{primary.base_url}"

    # ------------------------------------------------------------------
    # Safe non-driving actions (no driving-behavior mutations)
    # ------------------------------------------------------------------

    async def async_software_action(
        self, action: str, branch: str | None = None
    ) -> dict[str, Any]:
        """Trigger a safe updater action ('check', 'download', 'update', 'install')."""
        if action not in ("check", "download", "update", "install"):
            raise ValueError(f"Unsupported software action: {action}")
        payload: dict[str, Any] = {"action": action}
        if action != "check":
            if not branch:
                raise ValueError("Target branch is required for software install/update")
            payload["branch"] = branch
        data = await self._request("POST", "/api/software/action", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def async_set_navigation_destination(
        self,
        name: str,
        latitude: float,
        longitude: float,
        address: str | None = None,
    ) -> dict[str, Any]:
        """Send a navigation destination to StarPilot."""
        nav = await self.async_get_navigation_status()
        revision = str(nav.get("revision", "0"))
        destination: dict[str, Any] = {
            "name": name.strip(),
            "latitude": float(latitude),
            "longitude": float(longitude),
        }
        if address and address.strip():
            destination["address"] = address.strip()

        payload = {
            "action": "select",
            "revision": revision,
            "destination": destination,
        }
        data = await self._request("POST", "/api/navigation/action", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def async_clear_navigation_destination(self) -> dict[str, Any]:
        """Clear the active navigation destination on StarPilot."""
        nav = await self.async_get_navigation_status()
        revision = str(nav.get("revision", "0"))
        payload = {"action": "clear", "revision": revision}
        data = await self._request("POST", "/api/navigation/action", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def async_set_sentry_alert(self, alert_type: str, enabled: bool) -> dict[str, Any]:
        """Enable or disable a Sentry Mode alert type ('motion' or 'battery')."""
        if alert_type not in ("motion", "battery"):
            raise ValueError(f"Unsupported Sentry alert type: {alert_type}")
        payload = {
            "action": "setAlert",
            "alert": alert_type,
            "enabled": bool(enabled),
        }
        data = await self._request(
            "POST", "/api/sentry/notifications", json_body=payload
        )
        return data if isinstance(data, dict) else {}

    async def async_capture_camera_snapshot(self, camera: str) -> bytes:
        """Capture an on-demand JPEG snapshot from a parked camera ('wide', 'narrow', 'cabin')."""
        if camera not in CAMERAS:
            raise ValueError(f"Unsupported camera: {camera}")
        return await self._request(
            "POST",
            "/api/cameras/snapshot",
            json_body={"camera": camera},
            expect_bytes=True,
            timeout_seconds=CAMERA_REQUEST_TIMEOUT,
        )
