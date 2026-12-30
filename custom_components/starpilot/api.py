"""Async HTTP client for StarPilot's Galaxy API (Firestar Link, Local LAN, Tailscale)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from http.cookies import CookieError, SimpleCookie
from ipaddress import IPv4Address, ip_address, ip_network
import json
import logging
import re
import time
from typing import Any
from urllib.parse import parse_qs, urlencode, urlsplit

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
    MAX_IMAGE_BYTES,
    MAX_JSON_BYTES,
    PRIMARY_FAILBACK_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

FIRESTAR_SLUG_RE = re.compile(r"^[A-Za-z0-9]{16}$")
SENTRY_EVENT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
HOSTNAME_RE = re.compile(
    r"^(?=.{1,253}$)(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)*"
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$"
)
TAILSCALE_CGNAT = ip_network("100.64.0.0/10")
JPEG_SOI = b"\xff\xd8\xff"
_SAFE_ERROR_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]+")
_LOCAL_HOSTNAME_SUFFIXES = (
    ".local",
    ".lan",
    ".home",
    ".home.arpa",
    ".localdomain",
    ".internal",
)
_FIRESTAR_AUTH_ERROR_CODES = frozenset(
    {
        "invalid-password",
        "invalid_password",
        "bad-password",
        "wrong-password",
        "unauthorized",
        "auth-failed",
        "invalid-credentials",
        "invalid-auth",
    }
)


class StarPilotError(Exception):
    """Base exception for StarPilot Galaxy API errors."""


class StarPilotConnectionError(StarPilotError):
    """Raised when the StarPilot device is offline or unreachable."""


class StarPilotAuthError(StarPilotError):
    """Raised when authentication with Galaxy fails."""


class StarPilotActionError(StarPilotError):
    """Raised when a device action or optional feature is rejected (e.g., not parked)."""


class StarPilotRateLimitError(StarPilotError):
    """Raised when Galaxy or Firestar Link responds with HTTP 429."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class StarPilotEndpointMismatchError(StarPilotError):
    """Raised when primary and fallback endpoints point to different StarPilot vehicles."""


def normalize_firestar_slug(raw: str) -> str:
    """Extract and validate the 16-character slug from a Firestar Link URL or bare slug."""
    cleaned = raw.strip().rstrip("/")
    if FIRESTAR_SLUG_RE.fullmatch(cleaned):
        return cleaned

    parsed = urlsplit(cleaned if "://" in cleaned else f"https://{cleaned}")
    if parsed.scheme not in ("http", "https") or parsed.hostname != "galaxy.firestar.link":
        raise ValueError("Enter a valid galaxy.firestar.link URL or 16-character slug")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URL credentials are not allowed")

    parts = [part for part in parsed.path.split("/") if part]
    if not parts or not FIRESTAR_SLUG_RE.fullmatch(parts[0]):
        raise ValueError("Invalid 16-character Firestar Link slug")
    return parts[0]


def validate_tailscale_ipv4(raw: str) -> str:
    """Validate that a Tailscale host is a literal IPv4 address in 100.64.0.0/10.

    StarPilot's Galaxy HTTP server validates the Host header against the local
    socket IPv4 address, so Tailscale connections must use the IPv4 literal.
    """
    cleaned = raw.strip()
    if not cleaned or "@" in cleaned or "/" in cleaned or "?" in cleaned or "#" in cleaned:
        raise ValueError("Enter a plain Tailscale IPv4 address (100.64.0.0/10)")
    if cleaned.lower().startswith("https://"):
        raise ValueError("Tailscale direct Galaxy access uses HTTP over WireGuard, not HTTPS")
    if ":" in cleaned:
        raise ValueError("Enter only the Tailscale IPv4 address without port or scheme")

    try:
        addr = ip_address(cleaned)
    except ValueError as err:
        raise ValueError("Enter a literal Tailscale IPv4 address (100.x.y.z)") from err

    if not isinstance(addr, IPv4Address) or addr not in TAILSCALE_CGNAT:
        raise ValueError("Tailscale IP must be within 100.64.0.0/10")
    return str(addr)


def normalize_local_host(raw: str) -> str:
    """Validate a plain local LAN hostname or IPv4 address (rejecting schemes/paths/userinfo)."""
    cleaned = raw.strip()
    if not cleaned:
        raise ValueError("Enter a local hostname (e.g., galaxy.local) or IP address")
    if cleaned.lower().startswith("https://"):
        raise ValueError("Local Galaxy uses HTTP; remove https://")
    if "://" in cleaned:
        parsed = urlsplit(cleaned)
        if parsed.scheme != "http" or parsed.username or parsed.password or parsed.path not in ("", "/") or parsed.query or parsed.fragment:
            raise ValueError("Enter a plain hostname or IPv4 address without path or credentials")
        cleaned = parsed.hostname or ""
    if any(ch in cleaned for ch in ("/", "?", "#", "@", " ", "\t", "\r", "\n")):
        raise ValueError("Enter a plain hostname or IPv4 address without path or credentials")
    if ":" in cleaned:
        raise ValueError("Enter only the hostname or IPv4 address (set the port in the Port field)")

    cleaned = cleaned.rstrip(".")
    try:
        addr = ip_address(cleaned)
    except ValueError:
        if not HOSTNAME_RE.fullmatch(cleaned):
            raise ValueError("Invalid local hostname") from None
        lowered = cleaned.lower()
        if lowered == "localhost" or lowered.endswith(".localhost"):
            raise ValueError("Loopback hostnames are not allowed for local LAN mode") from None
        if "." in lowered and not lowered.endswith(_LOCAL_HOSTNAME_SUFFIXES):
            raise ValueError(
                "Enter a private LAN IPv4 address or local hostname (e.g. galaxy.local)"
            ) from None
        return cleaned

    if (
        not isinstance(addr, IPv4Address)
        or not addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_multicast
        or addr.is_reserved
        or addr.is_unspecified
    ):
        raise ValueError("Local LAN mode requires a private RFC1918 IPv4 address")
    return str(addr)


def validate_sentry_image_params(event_id: str, camera: str) -> tuple[str, str]:
    """Validate Sentry event ID and camera name before URL path interpolation."""
    if not isinstance(event_id, str) or not SENTRY_EVENT_ID_RE.fullmatch(event_id):
        raise ValueError("Invalid Sentry event ID")
    if not isinstance(camera, str) or camera not in CAMERAS:
        raise ValueError("Invalid Sentry camera name")
    return event_id, camera


@dataclass(frozen=True)
class GalaxyEndpoint:
    """Normalized connection endpoint for a StarPilot Galaxy instance."""

    mode: str
    base_url: str
    origin: str
    slug: str | None = None

    @property
    def redacted_label(self) -> str:
        """Safe label for logs and error strings (never exposes Firestar slug)."""
        if self.mode == CONN_FIRESTAR:
            return f"{FIRESTAR_BASE_ORIGIN}/<redacted>"
        return self.base_url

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
        base = f"http://{norm_host}" if port == 80 else f"http://{norm_host}:{port}"
        return cls(mode=CONN_LOCAL, base_url=base, origin=base)

    @classmethod
    def from_tailscale(cls, ip_str: str, port: int = DEFAULT_LOCAL_PORT) -> GalaxyEndpoint:
        """Create an endpoint for Tailscale IPv4 access."""
        norm_ip = validate_tailscale_ipv4(ip_str)
        base = f"http://{norm_ip}:{port}"
        return cls(mode=CONN_TAILSCALE, base_url=base, origin=base)


class StarPilotGalaxyClient:
    """Async client for StarPilot's Galaxy HTTP API with isolated sessions and failover."""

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
        self._cookies: dict[str, dict[str, str]] = {}
        self._auth_locks: dict[str, asyncio.Lock] = {
            ep.base_url: asyncio.Lock() for ep in self._endpoints
        }
        self._active_endpoint: GalaxyEndpoint = self._endpoints[0]
        self._last_primary_probe: float = 0.0

    @property
    def active_endpoint(self) -> GalaxyEndpoint:
        """Return the currently active endpoint."""
        return self._active_endpoint

    @property
    def endpoints(self) -> list[GalaxyEndpoint]:
        """Return configured endpoints."""
        return list(self._endpoints)

    def _ordered_endpoints(self) -> list[GalaxyEndpoint]:
        """Try the active endpoint first, periodically probing primary to fail back."""
        if len(self._endpoints) == 1:
            return self._endpoints

        primary = self._endpoints[0]
        now = time.monotonic()
        if (
            self._active_endpoint != primary
            and (now - self._last_primary_probe) >= PRIMARY_FAILBACK_INTERVAL
        ):
            self._last_primary_probe = now
            return list(self._endpoints)

        others = [ep for ep in self._endpoints if ep != self._active_endpoint]
        return [self._active_endpoint, *others]

    def _extract_all_cookies(self, response: aiohttp.ClientResponse) -> dict[str, str]:
        """Extract all non-empty cookies from response.cookies and Set-Cookie headers."""
        found: dict[str, str] = {}
        for name, morsel in response.cookies.items():
            if morsel.value:
                found[name] = morsel.value

        for header_val in response.headers.getall("Set-Cookie", ()):
            parsed: SimpleCookie[str] = SimpleCookie()
            try:
                parsed.load(header_val)
            except CookieError:
                _LOGGER.debug("Ignoring malformed Set-Cookie header from Galaxy")
                continue
            for name, morsel in parsed.items():
                if morsel.value:
                    found[name] = morsel.value
        return found

    def _extract_cookie(
        self, response: aiohttp.ClientResponse, cookie_name: str
    ) -> str | None:
        """Extract a named cookie from response cookies or Set-Cookie headers."""
        return self._extract_all_cookies(response).get(cookie_name)

    def _extract_session_cookie(self, response: aiohttp.ClientResponse) -> str | None:
        """Extract galaxy_session cookie from response headers or cookies."""
        return self._extract_cookie(response, "galaxy_session")

    def _cookie_header(self, base_url: str) -> str | None:
        """Serialize per-endpoint cookies for the Cookie request header."""
        jar = self._cookies.get(base_url)
        if not jar:
            return None
        return "; ".join(f"{name}={val}" for name, val in jar.items())

    async def _authenticate(
        self, endpoint: GalaxyEndpoint, *, stale_cookie: str | None = None
    ) -> None:
        """Authenticate against endpoint with double-checked locking to prevent races."""
        lock = self._auth_locks[endpoint.base_url]
        async with lock:
            current = self._cookie_header(endpoint.base_url)
            if current and current != stale_cookie:
                return
            if stale_cookie is not None and current == stale_cookie:
                self._cookies.pop(endpoint.base_url, None)

            if endpoint.mode == CONN_FIRESTAR:
                await self._authenticate_firestar(endpoint)
            else:
                await self._authenticate_direct(endpoint)

    async def _authenticate_firestar(self, endpoint: GalaxyEndpoint) -> None:
        """Authenticate via galaxy.firestar.link's two-step gateway auth flow.

        Step 1: GET /<slug> sets the galaxy_login_device=<slug> cookie.
        Step 2: POST /_gateway/devices/auth with Cookie: galaxy_login_device=<slug>
                and form-encoded password returns Set-Cookie: galaxy_session=...
        """
        if not self._password:
            raise StarPilotAuthError("Password is required for Firestar Link access")
        if not endpoint.slug:
            raise StarPilotError("Firestar Link endpoint is missing device slug")

        timeout = aiohttp.ClientTimeout(total=self._timeout)
        login_device = endpoint.slug

        try:
            async with self._session.get(
                endpoint.base_url,
                allow_redirects=False,
                timeout=timeout,
            ) as init_resp:
                if init_resp.status in (502, 503, 504):
                    raise StarPilotConnectionError(
                        f"Device offline via Firestar Link (HTTP {init_resp.status})"
                    )
                init_cookies = self._extract_all_cookies(init_resp)
                if "galaxy_session" in init_cookies:
                    self._cookies[endpoint.base_url] = init_cookies
                    return
                if "galaxy_login_device" in init_cookies:
                    login_device = init_cookies["galaxy_login_device"]

            auth_url = f"{endpoint.origin}/_gateway/devices/auth"
            headers = {
                "Origin": endpoint.origin,
                "Referer": endpoint.base_url,
                "Cookie": f"galaxy_login_device={login_device}",
                "Content-Type": "application/x-www-form-urlencoded",
            }
            body = urlencode({"password": self._password})

            async with self._session.post(
                auth_url,
                data=body,
                headers=headers,
                allow_redirects=False,
                timeout=timeout,
            ) as resp:
                if resp.status == 429:
                    raise StarPilotRateLimitError(
                        "Firestar Link rate-limited authentication",
                        retry_after=self._parse_retry_after(resp),
                    )
                if resp.status in (502, 503, 504):
                    raise StarPilotConnectionError(
                        f"Device offline via Firestar Link (HTTP {resp.status})"
                    )
                location = resp.headers.get("Location", "")
                loc_lower = location.lower()
                error_code = self._extract_safe_redirect_error(location)

                # Always inspect gateway redirect errors BEFORE accepting any cookies
                # (prevents edge/proxy cookies like __cf_bm from masking an offline/error redirect).
                if resp.status in (301, 302, 303, 307, 308):
                    if any(
                        hint in loc_lower
                        for hint in ("unreachable", "offline", "timeout", "unavailable")
                    ):
                        raise StarPilotConnectionError(
                            "Device is unreachable via Firestar Link"
                        )
                    if error_code and error_code.lower() in _FIRESTAR_AUTH_ERROR_CODES:
                        raise StarPilotAuthError(
                            "Invalid Galaxy password for Firestar Link"
                        )

                resp_cookies = self._extract_all_cookies(resp)
                # Drop transient login-device cookie if gateway re-emitted it; require galaxy_session.
                session_cookies = {
                    k: v for k, v in resp_cookies.items() if k != "galaxy_login_device"
                }
                if "galaxy_session" in session_cookies:
                    self._cookies[endpoint.base_url] = session_cookies
                    return

                _LOGGER.warning(
                    "Firestar Link auth failed: status=%s error_code=%s cookie_names=%s",
                    resp.status,
                    error_code or "none",
                    sorted(resp_cookies.keys()),
                )
                if resp.status in (301, 302, 303, 307, 308):
                    raise StarPilotConnectionError(
                        "Firestar Link gateway did not issue a session cookie"
                    )
                if resp.status in (401, 403):
                    raise StarPilotAuthError("Invalid Galaxy password for Firestar Link")
                raise StarPilotConnectionError(
                    f"Unexpected Firestar Link auth response: HTTP {resp.status}"
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StarPilotConnectionError(
                f"Unable to reach Firestar Link gateway: {type(err).__name__}"
            ) from err

    async def _authenticate_direct(self, endpoint: GalaxyEndpoint) -> None:
        """Authenticate directly with Galaxy on LAN or Tailscale (never follows redirects)."""
        timeout = aiohttp.ClientTimeout(total=self._timeout)

        if not self._password:
            if endpoint.mode == CONN_TAILSCALE:
                raise StarPilotAuthError("Password is required for Tailscale access")
            session_url = f"{endpoint.base_url}/api/auth/session"
            try:
                async with self._session.get(
                    session_url, allow_redirects=False, timeout=timeout
                ) as resp:
                    if resp.status == 429:
                        raise StarPilotRateLimitError(
                            "Galaxy rate-limited authentication",
                            retry_after=self._parse_retry_after(resp),
                        )
                    cookie = self._extract_session_cookie(resp)
                    if cookie:
                        self._cookies[endpoint.base_url] = {"galaxy_session": cookie}
                        return
                    if resp.status == 200:
                        data = await self._safe_json(resp)
                        if isinstance(data, dict) and data.get("authenticated"):
                            return
                        if isinstance(data, dict) and data.get("authenticated") is False:
                            raise StarPilotAuthError(
                                "Galaxy requires a password; configure one in the integration"
                            )
                    if resp.status in (401, 403):
                        raise StarPilotAuthError(
                            "Galaxy requires a password on this device"
                        )
                    raise StarPilotConnectionError(
                        f"Galaxy unavailable at {endpoint.redacted_label} (HTTP {resp.status})"
                    )
            except (aiohttp.ClientError, TimeoutError) as err:
                raise StarPilotConnectionError(
                    f"Unable to reach Galaxy at {endpoint.redacted_label}: {type(err).__name__}"
                ) from err

        login_url = f"{endpoint.base_url}/api/auth/login"
        headers = {
            "Origin": endpoint.origin,
            "Content-Type": "application/json",
        }
        try:
            async with self._session.post(
                login_url,
                json={"password": self._password},
                headers=headers,
                allow_redirects=False,
                timeout=timeout,
            ) as resp:
                if resp.status == 429:
                    raise StarPilotRateLimitError(
                        "Galaxy rate-limited login",
                        retry_after=self._parse_retry_after(resp),
                    )
                cookie = self._extract_session_cookie(resp)
                if resp.status == 200:
                    if not cookie:
                        raise StarPilotAuthError(
                            "Galaxy login succeeded without issuing a session cookie"
                        )
                    self._cookies[endpoint.base_url] = {"galaxy_session": cookie}
                    return
                if resp.status in (401, 403):
                    raise StarPilotAuthError("Invalid Galaxy password")
                if resp.status == 503:
                    err_text = await self._safe_error_message(resp)
                    if not err_text or any(
                        hint in err_text.lower()
                        for hint in ("unreachable", "offline", "timed out", "timeout", "cannot be reached")
                    ):
                        raise StarPilotConnectionError(
                            err_text or f"Galaxy unavailable (HTTP {resp.status})"
                        )
                    raise StarPilotActionError(err_text)
                if resp.status in (301, 302, 303, 307, 308):
                    raise StarPilotConnectionError(
                        f"Unexpected redirect from {endpoint.redacted_label} (HTTP {resp.status})"
                    )
                if resp.status in (502, 504):
                    raise StarPilotConnectionError(f"Galaxy unavailable (HTTP {resp.status})")
                raise StarPilotConnectionError(
                    f"Unexpected login status from {endpoint.redacted_label}: HTTP {resp.status}"
                )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StarPilotConnectionError(
                f"Unable to reach Galaxy at {endpoint.redacted_label}: {type(err).__name__}"
            ) from err

    @staticmethod
    def _sanitize_error_text(raw: str) -> str:
        """Remove control characters and cap server error text length for safe logs/UI."""
        cleaned = _CONTROL_CHAR_RE.sub(" ", raw).strip()
        if len(cleaned) > 200:
            return cleaned[:197] + "..."
        return cleaned

    @staticmethod
    def _extract_safe_redirect_error(location: str) -> str | None:
        """Return allowlisted error query code from a redirect Location without leaking params."""
        query = urlsplit(location).query
        if not query:
            return None
        values = parse_qs(query, keep_blank_values=False).get("error")
        if not values:
            return None
        code = values[0].strip()
        if _SAFE_ERROR_CODE_RE.fullmatch(code):
            return code
        return "redacted"

    @staticmethod
    def _parse_retry_after(resp: aiohttp.ClientResponse) -> float | None:
        """Parse integer/float Retry-After seconds header, clamped to [1, 900]."""
        raw = resp.headers.get("Retry-After", "").strip()
        if not raw:
            return None
        try:
            secs = float(raw)
        except ValueError:
            return None
        if secs <= 0:
            return None
        return min(900.0, max(1.0, secs))

    @staticmethod
    def _is_firestar_login_redirect(location: str) -> bool:
        """Return True when a Firestar redirect points to the gateway login/auth flow."""
        if not location:
            return True
        path = urlsplit(location).path
        return path in ("", "/", "/login") or path.startswith("/_gateway/")

    @staticmethod
    async def _read_bounded_bytes(
        resp: aiohttp.ClientResponse,
        max_bytes: int = MAX_IMAGE_BYTES,
        *,
        kind: str = "Image",
    ) -> bytes:
        """Read response body up to max_bytes to prevent unbounded memory growth."""
        content_len = resp.headers.get("Content-Length")
        if content_len and content_len.isdigit() and int(content_len) > max_bytes:
            raise StarPilotError(
                f"{kind} response exceeds {max_bytes} byte safety limit"
            )
        buf = bytearray()
        async for chunk in resp.content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise StarPilotError(
                    f"{kind} response exceeds {max_bytes} byte safety limit"
                )
        return bytes(buf)

    @classmethod
    async def _safe_json(cls, resp: aiohttp.ClientResponse) -> Any:
        """Parse JSON safely with a byte-size cap, converting malformed payloads to StarPilotError."""
        try:
            content = getattr(resp, "content", None)
            if content is not None and hasattr(content, "iter_chunked"):
                raw = await cls._read_bounded_bytes(
                    resp, max_bytes=MAX_JSON_BYTES, kind="JSON"
                )
                if raw:
                    return json.loads(raw.decode("utf-8"))
            return await resp.json(content_type=None)
        except StarPilotError:
            raise
        except (
            UnicodeDecodeError,
            ValueError,
            json.JSONDecodeError,
            aiohttp.ContentTypeError,
        ) as err:
            raise StarPilotError("Malformed JSON response from Galaxy") from err

    @classmethod
    async def _safe_error_message(cls, resp: aiohttp.ClientResponse) -> str:
        """Extract sanitized JSON error message if present without raising."""
        try:
            data = await cls._safe_json(resp)
            if isinstance(data, dict) and isinstance(data.get("error"), str):
                return cls._sanitize_error_text(data["error"])
        except Exception:  # noqa: BLE001
            pass
        return ""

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
        headers: dict[str, str] = {
            "Accept": "application/json" if not expect_bytes else "image/jpeg, */*"
        }
        if method != "GET":
            headers["Origin"] = endpoint.origin
            headers["Referer"] = f"{endpoint.base_url}/"
            if json_body is not None:
                headers["Content-Type"] = "application/json"

        sent_cookie = self._cookie_header(endpoint.base_url)
        if sent_cookie:
            headers["Cookie"] = sent_cookie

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
                if resp.status == 429:
                    raise StarPilotRateLimitError(
                        f"Galaxy rate-limited request to {path}",
                        retry_after=self._parse_retry_after(resp),
                    )

                if resp.status in (301, 302, 303, 307, 308, 401):
                    location = resp.headers.get("Location", "")
                    loc_lower = location.lower()
                    if resp.status != 401 and endpoint.mode != CONN_FIRESTAR:
                        raise StarPilotConnectionError(
                            f"Unexpected redirect from {endpoint.redacted_label} (HTTP {resp.status})"
                        )
                    if resp.status != 401 and any(
                        hint in loc_lower
                        for hint in ("unreachable", "offline", "timeout", "unavailable")
                    ):
                        raise StarPilotConnectionError(
                            "Device is unreachable via Firestar Link"
                        )
                    can_replay_after_reauth = (
                        method == "GET"
                        or resp.status == 401
                        or (
                            endpoint.mode == CONN_FIRESTAR
                            and self._is_firestar_login_redirect(location)
                        )
                    )
                    if allow_reauth and can_replay_after_reauth:
                        await self._authenticate(endpoint, stale_cookie=sent_cookie)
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
                    if resp.status != 401 and not self._is_firestar_login_redirect(location):
                        raise StarPilotConnectionError(
                            f"Unexpected redirect from {endpoint.redacted_label} (HTTP {resp.status})"
                        )
                    _LOGGER.warning(
                        "StarPilot API rejected session on %s (%s): status=%s cookie_names=%s",
                        path,
                        endpoint.mode,
                        resp.status,
                        sorted((self._cookies.get(endpoint.base_url) or {}).keys()),
                    )
                    raise StarPilotAuthError("Galaxy session rejected or expired")

                if resp.status == 403:
                    err_text = await self._safe_error_message(resp)
                    raise StarPilotActionError(
                        err_text or "Access forbidden by Galaxy endpoint"
                    )

                if resp.status == 503:
                    err_text = await self._safe_error_message(resp)
                    low_err = err_text.lower()
                    if (
                        not err_text
                        or path == "/api/device/state"
                        or any(
                            hint in low_err
                            for hint in (
                                "cannot be reached",
                                "unreachable",
                                "offline",
                                "timed out",
                                "timeout",
                                "bad gateway",
                                "tunnel",
                            )
                        )
                    ):
                        raise StarPilotConnectionError(
                            err_text
                            or f"Galaxy unavailable at {endpoint.redacted_label} (HTTP 503)"
                        )
                    # StarPilot returns 503 + JSON {"error": "..."} for unavailable optional features.
                    raise StarPilotActionError(err_text)

                if resp.status in (502, 504):
                    raise StarPilotConnectionError(
                        f"Galaxy unavailable at {endpoint.redacted_label} (HTTP {resp.status})"
                    )

                if resp.status in (400, 404, 405, 409):
                    err_text = await self._safe_error_message(resp)
                    raise StarPilotActionError(
                        err_text or f"Galaxy rejected request (HTTP {resp.status})"
                    )

                if resp.status >= 400:
                    err_text = await self._safe_error_message(resp)
                    raise StarPilotError(err_text or f"HTTP {resp.status}")

                new_cookies = self._extract_all_cookies(resp)
                if new_cookies:
                    existing = self._cookies.setdefault(endpoint.base_url, {})
                    for k, v in new_cookies.items():
                        if k != "galaxy_login_device":
                            existing[k] = v

                content_type = resp.headers.get("Content-Type", "").lower()
                if "text/html" in content_type:
                    # Firestar Link gateway renders login HTML with HTTP 200 when unauthenticated.
                    if endpoint.mode == CONN_FIRESTAR:
                        if allow_reauth:
                            await self._authenticate(endpoint, stale_cookie=sent_cookie)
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
                    raise StarPilotConnectionError(
                        f"Unexpected HTML response from {endpoint.redacted_label}{path}"
                    )

                if expect_bytes:
                    raw = await self._read_bounded_bytes(resp)
                    if not raw.startswith(JPEG_SOI):
                        raise StarPilotError("Expected JPEG image data from Galaxy")
                    return raw

                return await self._safe_json(resp)
        except (aiohttp.ClientError, TimeoutError) as err:
            raise StarPilotConnectionError(
                f"Connection failed to {endpoint.redacted_label}{path}: {type(err).__name__}"
            ) from err

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        json_body: dict[str, Any] | None = None,
        expect_bytes: bool = False,
        timeout_seconds: float | None = None,
        allow_failover: bool | None = None,
    ) -> Any:
        """Send request; fail over across endpoints for safe/idempotent reads only."""
        can_failover = (method == "GET") if allow_failover is None else allow_failover
        endpoints = self._ordered_endpoints() if can_failover else [self._active_endpoint]

        last_conn_err: StarPilotConnectionError | None = None
        for endpoint in endpoints:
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
                    endpoint.redacted_label,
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
        valid_id, valid_cam = validate_sentry_image_params(event_id, camera)
        return await self._request(
            "GET",
            f"/api/sentry/image/{valid_id}/{valid_cam}",
            expect_bytes=True,
        )

    async def async_get_crash_reports(self) -> dict[str, Any]:
        """Fetch crash report inventory summary."""
        data = await self._request("GET", "/api/crash-reports")
        return data if isinstance(data, dict) else {}

    async def async_validate_endpoint(self, endpoint: GalaxyEndpoint) -> dict[str, Any]:
        """Validate a specific endpoint's reachability and credentials."""
        name_resp = await self._request_endpoint(endpoint, "GET", "/api/galaxy/device-name")
        device_name = (
            name_resp.get("name", "").strip()
            if isinstance(name_resp, dict) and isinstance(name_resp.get("name"), str)
            else ""
        )

        galaxy_status: dict[str, Any] = {}
        software_status: dict[str, Any] = {}
        system_summary: dict[str, Any] = {}
        for path, target in (
            ("/api/galaxy/status", "galaxy"),
            ("/api/software/status", "software"),
            ("/api/system/summary", "system"),
        ):
            try:
                val = await self._request_endpoint(endpoint, "GET", path)
            except StarPilotAuthError:
                raise
            except StarPilotError:
                continue
            if isinstance(val, dict):
                if target == "galaxy":
                    galaxy_status = val
                elif target == "software":
                    software_status = val
                elif target == "system":
                    system_summary = val

        return {
            "device_name": device_name,
            "galaxy_status": galaxy_status,
            "software_status": software_status,
            "device_type": system_summary.get("deviceType"),
            "active_mode": endpoint.mode,
        }

    @staticmethod
    def _extract_endpoint_slug(
        endpoint: GalaxyEndpoint, galaxy_status: dict[str, Any]
    ) -> str | None:
        """Return canonical Firestar Link slug for an endpoint, if known."""
        if endpoint.slug:
            return endpoint.slug
        remote_url = galaxy_status.get("url") if isinstance(galaxy_status, dict) else None
        if isinstance(remote_url, str) and remote_url:
            try:
                return normalize_firestar_slug(remote_url)
            except ValueError:
                return None
        return None

    async def async_validate_connection(
        self, *, validate_fallback: bool = False
    ) -> dict[str, Any]:
        """Validate primary (and optionally fallback) endpoints; verify same vehicle identity."""
        primary_ep = self._endpoints[0]
        primary_info = await self.async_validate_endpoint(primary_ep)
        self._active_endpoint = primary_ep
        primary_slug = self._extract_endpoint_slug(
            primary_ep, primary_info.get("galaxy_status", {})
        )

        if validate_fallback and len(self._endpoints) > 1:
            for ep in self._endpoints[1:]:
                try:
                    fb_info = await self.async_validate_endpoint(ep)
                except StarPilotAuthError:
                    raise
                except StarPilotConnectionError as err:
                    raise StarPilotConnectionError(
                        f"Fallback endpoint ({ep.mode}) unreachable"
                    ) from err
                fb_slug = self._extract_endpoint_slug(
                    ep, fb_info.get("galaxy_status", {})
                )
                if primary_slug and fb_slug and primary_slug != fb_slug:
                    raise StarPilotEndpointMismatchError(
                        "Primary and fallback endpoints belong to different StarPilot devices"
                    )

        unique_id = self._derive_unique_id(primary_info["galaxy_status"])
        return {**primary_info, "unique_id": unique_id}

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
    # Safe non-driving actions (no driving-behavior mutations, never auto-replayed)
    # ------------------------------------------------------------------

    async def async_software_action(
        self, action: str, branch: str | None = None
    ) -> dict[str, Any]:
        """Trigger a safe updater action ('check', 'download', 'update', 'install').

        StarPilot's Galaxy UpdaterProcess lazily subscribes to managerState and
        requires a fresh packet (<3s old), returning HTTP 409 'Getting the updater ready…'
        on the first call after idle. Warm /api/software/status and retry briefly if needed.
        """
        if action not in ("check", "download", "update", "install"):
            raise ValueError(f"Unsupported software action: {action}")
        payload: dict[str, Any] = {"action": action}
        if action != "check":
            if not branch:
                raise ValueError("Target branch is required for software install/update")
            payload["branch"] = branch

        for attempt in range(3):
            if attempt > 0:
                await asyncio.sleep(1.2)
            # Warm/drain Galaxy's managerState SubMaster via /api/software/status first.
            try:
                await self._request(
                    "GET", "/api/software/status", allow_failover=False
                )
            except StarPilotActionError:
                pass
            try:
                data = await self._request(
                    "POST",
                    "/api/software/action",
                    json_body=payload,
                    allow_failover=False,
                )
                return data if isinstance(data, dict) else {}
            except StarPilotActionError as err:
                if "getting the updater ready" in str(err).lower() and attempt < 2:
                    continue
                raise

        return {}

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
        data = await self._request(
            "POST", "/api/navigation/action", json_body=payload, allow_failover=False
        )
        return data if isinstance(data, dict) else {}

    async def async_clear_navigation_destination(self) -> dict[str, Any]:
        """Clear the active navigation destination on StarPilot."""
        nav = await self.async_get_navigation_status()
        revision = str(nav.get("revision", "0"))
        payload = {"action": "clear", "revision": revision}
        data = await self._request(
            "POST", "/api/navigation/action", json_body=payload, allow_failover=False
        )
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
            "POST",
            "/api/sentry/notifications",
            json_body=payload,
            allow_failover=False,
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
            allow_failover=False,
        )
