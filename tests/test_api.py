"""Tests for StarPilotGalaxyClient (Firestar Link, Local LAN, Tailscale, fallback, auth)."""

from __future__ import annotations

from collections.abc import Callable
from http.cookies import SimpleCookie
from typing import Any

import aiohttp
import pytest

from custom_components.starpilot.api import (
    GalaxyEndpoint,
    StarPilotActionError,
    StarPilotAuthError,
    StarPilotConnectionError,
    StarPilotGalaxyClient,
    normalize_firestar_slug,
    normalize_local_host,
    validate_tailscale_ipv4,
)
from custom_components.starpilot.const import CONN_FIRESTAR, CONN_LOCAL, CONN_TAILSCALE

from .fixtures import (
    DEVICE_NAME_RESPONSE,
    DEVICE_STATE_DRIVING,
    FIRESTAR_URL,
    GALAXY_STATUS_RESPONSE,
    NAVIGATION_STATUS_RESPONSE,
    SENTRY_NOTIFICATIONS_RESPONSE,
    SOFTWARE_STATUS_RESPONSE,
    SYSTEM_SUMMARY_NORMAL,
    VALID_SLUG,
)


class FakeResponse:
    """Minimal async context manager emulating aiohttp.ClientResponse."""

    def __init__(
        self,
        status: int = 200,
        *,
        json_data: Any = None,
        body_bytes: bytes | None = None,
        content_type: str = "application/json",
        cookies: dict[str, str] | None = None,
        set_cookie_headers: list[str] | None = None,
    ) -> None:
        self.status = status
        self._json_data = json_data
        self._body_bytes = body_bytes
        self.cookies: SimpleCookie[str] = SimpleCookie()
        for k, v in (cookies or {}).items():
            self.cookies[k] = v

        class _Headers:
            def __init__(self, ct: str, sc: list[str]) -> None:
                self._ct = ct
                self._sc = sc

            def get(self, key: str, default: str = "") -> str:
                if key.lower() == "content-type":
                    return self._ct
                return default

            def getall(self, key: str, default: tuple[str, ...] = ()) -> list[str] | tuple[str, ...]:
                if key.lower() == "set-cookie":
                    return self._sc
                return default

        self.headers = _Headers(content_type, set_cookie_headers or [])

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        if self._json_data is None:
            raise ValueError("No JSON body")
        return self._json_data

    async def read(self) -> bytes:
        return self._body_bytes or b""


class FakeSession:
    """Programmable aiohttp.ClientSession substitute."""

    def __init__(
        self,
        handler: Callable[[str, str, dict[str, Any]], FakeResponse | Exception],
    ) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def _dispatch(self, method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        self.calls.append((method, url, kwargs))
        result = self._handler(method, url, kwargs)
        if isinstance(result, Exception):
            raise result
        return result

    def request(self, method: str, url: str, **kwargs: Any) -> FakeResponse:
        return self._dispatch(method, url, kwargs)

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._dispatch("GET", url, kwargs)

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        return self._dispatch("POST", url, kwargs)


def test_endpoint_normalization_and_validation() -> None:
    """Verify URL/slug/IPv4 normalization rules."""
    assert normalize_firestar_slug(VALID_SLUG) == VALID_SLUG
    assert normalize_firestar_slug(FIRESTAR_URL) == VALID_SLUG
    assert normalize_firestar_slug(f"{FIRESTAR_URL}/settings") == VALID_SLUG
    with pytest.raises(ValueError):
        normalize_firestar_slug("https://example.com/AbCdEfGh12345678")
    with pytest.raises(ValueError):
        normalize_firestar_slug("too-short")

    assert validate_tailscale_ipv4("100.64.12.34") == "100.64.12.34"
    assert validate_tailscale_ipv4("http://100.64.12.34:8082") == "100.64.12.34"
    with pytest.raises(ValueError):
        validate_tailscale_ipv4("my-comma.tailnet.ts.net")

    assert normalize_local_host("http://galaxy.local:8082/") == "galaxy.local"
    assert normalize_local_host("192.168.1.50:8082") == "192.168.1.50"

    fs_ep = GalaxyEndpoint.from_firestar(VALID_SLUG)
    assert fs_ep.mode == CONN_FIRESTAR
    assert fs_ep.base_url == FIRESTAR_URL
    assert fs_ep.slug == VALID_SLUG

    lan_ep = GalaxyEndpoint.from_local("galaxy.local", 8082)
    assert lan_ep.mode == CONN_LOCAL
    assert lan_ep.base_url == "http://galaxy.local:8082"

    ts_ep = GalaxyEndpoint.from_tailscale("100.100.10.2", 8082)
    assert ts_ep.mode == CONN_TAILSCALE
    assert ts_ep.base_url == "http://100.100.10.2:8082"


async def test_firestar_gateway_auth_and_requests() -> None:
    """Firestar Link posts password to /_gateway/devices/auth and sends galaxy_session cookie."""

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if method == "POST" and url == "https://galaxy.firestar.link/_gateway/devices/auth":
            assert kwargs["headers"]["Referer"] == f"{FIRESTAR_URL}/"
            assert "password=secret123" in kwargs["data"]
            return FakeResponse(
                302,
                cookies={"galaxy_session": f"{VALID_SLUG}:deadbeef"},
            )
        if url == f"{FIRESTAR_URL}/api/device/state":
            assert kwargs["headers"]["Cookie"] == f"galaxy_session={VALID_SLUG}:deadbeef"
            return FakeResponse(200, json_data=DEVICE_STATE_DRIVING)
        raise AssertionError(f"Unexpected call: {method} {url}")

    session = FakeSession(handler)
    client = StarPilotGalaxyClient(
        session,  # type: ignore[arg-type]
        [GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
        password="secret123",
    )
    state = await client.async_get_device_state()
    assert state["state"] == "driving"
    assert len(session.calls) == 2


async def test_firestar_invalid_password_raises_auth_error() -> None:
    """Wrong password on Firestar Link returns HTML 200 without cookie -> StarPilotAuthError."""

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        return FakeResponse(200, content_type="text/html", body_bytes=b"<p>Wrong</p>")

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_firestar(VALID_SLUG)],
        password="wrong",
    )
    with pytest.raises(StarPilotAuthError):
        await client.async_get_device_state()


async def test_local_lan_login_and_reauth_on_401() -> None:
    """Direct LAN client authenticates via /api/auth/login and re-authenticates once on 401."""
    token_seq = iter(["tok_1", "tok_2"])
    first_state_call = True

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        nonlocal first_state_call
        if url.endswith("/api/auth/login"):
            assert kwargs["json"] == {"password": "pw"}
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": next(token_seq)})
        if url.endswith("/api/device/state"):
            if first_state_call:
                first_state_call = False
                return FakeResponse(401, json_data={"error": "expired"})
            assert kwargs["headers"]["Cookie"] == "galaxy_session=tok_2"
            return FakeResponse(200, json_data=DEVICE_STATE_DRIVING)
        raise AssertionError(f"Unexpected {method} {url}")

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_local("galaxy.local", 8082)],
        password="pw",
    )
    result = await client.async_get_device_state()
    assert result["state"] == "driving"


async def test_primary_to_fallback_failover() -> None:
    """When Local LAN is unreachable, client seamlessly fails over to Firestar Link."""

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse | Exception:
        if url.startswith("http://galaxy.local:8082"):
            return aiohttp.ClientConnectionError("LAN unreachable")
        if url == "https://galaxy.firestar.link/_gateway/devices/auth":
            return FakeResponse(302, cookies={"galaxy_session": "remote_tok"})
        if url == f"{FIRESTAR_URL}/api/device/state":
            return FakeResponse(200, json_data=DEVICE_STATE_DRIVING)
        raise AssertionError(f"Unexpected {method} {url}")

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [
            GalaxyEndpoint.from_local("galaxy.local", 8082),
            GalaxyEndpoint.from_firestar(FIRESTAR_URL),
        ],
        password="pw",
    )
    res = await client.async_get_device_state()
    assert res["state"] == "driving"
    assert client.active_endpoint.mode == CONN_FIRESTAR


async def test_safe_actions_and_409_rejection() -> None:
    """Verify navigation select/clear, sentry setAlert, camera snapshot, and 409 error mapping."""
    received_posts: list[tuple[str, dict[str, Any]]] = []

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/api/auth/login"):
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": "tok"})
        if url.endswith("/api/navigation/status"):
            return FakeResponse(200, json_data=NAVIGATION_STATUS_RESPONSE)
        if url.endswith("/api/navigation/action"):
            received_posts.append(("nav", kwargs["json"]))
            return FakeResponse(200, json_data={"ok": True})
        if url.endswith("/api/sentry/notifications"):
            received_posts.append(("sentry", kwargs["json"]))
            return FakeResponse(200, json_data=SENTRY_NOTIFICATIONS_RESPONSE)
        if url.endswith("/api/cameras/snapshot"):
            received_posts.append(("cam", kwargs["json"]))
            return FakeResponse(200, body_bytes=b"\xff\xd8\xffJPEG", content_type="image/jpeg")
        if url.endswith("/api/software/action"):
            return FakeResponse(409, json_data={"error": "Vehicle is not safely parked"})
        if url.endswith("/api/galaxy/device-name"):
            return FakeResponse(200, json_data=DEVICE_NAME_RESPONSE)
        if url.endswith("/api/galaxy/status"):
            return FakeResponse(200, json_data=GALAXY_STATUS_RESPONSE)
        if url.endswith("/api/software/status"):
            return FakeResponse(200, json_data=SOFTWARE_STATUS_RESPONSE)
        if url.endswith("/api/system/summary"):
            return FakeResponse(200, json_data=SYSTEM_SUMMARY_NORMAL)
        raise AssertionError(f"Unexpected {method} {url}")

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_local("192.168.1.20", 8082)],
        password="pw",
    )

    await client.async_set_navigation_destination("Home", 40.7, -74.0, address="1 Main St")
    assert received_posts[-1] == (
        "nav",
        {
            "action": "select",
            "revision": "rev-42",
            "destination": {
                "name": "Home",
                "latitude": 40.7,
                "longitude": -74.0,
                "address": "1 Main St",
            },
        },
    )

    await client.async_clear_navigation_destination()
    assert received_posts[-1] == ("nav", {"action": "clear", "revision": "rev-42"})

    await client.async_set_sentry_alert("motion", False)
    assert received_posts[-1] == (
        "sentry",
        {"action": "setAlert", "alert": "motion", "enabled": False},
    )

    jpg = await client.async_capture_camera_snapshot("wide")
    assert jpg.startswith(b"\xff\xd8\xff")
    assert received_posts[-1] == ("cam", {"camera": "wide"})

    with pytest.raises(StarPilotActionError, match="not safely parked"):
        await client.async_software_action("check")

    meta = await client.async_validate_connection()
    assert meta["device_name"] == "My Civic"
    assert meta["unique_id"] == f"starpilot_{VALID_SLUG}"
