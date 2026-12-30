"""Tests for StarPilotGalaxyClient (auth, cookie isolation, validation, failover, security)."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from http.cookies import SimpleCookie
from typing import Any

import aiohttp
from aiohttp import web
import pytest

from custom_components.starpilot.api import (
    GalaxyEndpoint,
    StarPilotActionError,
    StarPilotAuthError,
    StarPilotConnectionError,
    StarPilotEndpointMismatchError,
    StarPilotError,
    StarPilotGalaxyClient,
    StarPilotRateLimitError,
    normalize_firestar_slug,
    normalize_local_host,
    validate_sentry_image_params,
    validate_tailscale_ipv4,
)
from custom_components.starpilot.const import (
    CONN_FIRESTAR,
    CONN_LOCAL,
    CONN_TAILSCALE,
    MAX_IMAGE_BYTES,
    MAX_JSON_BYTES,
)

from .fixtures import (
    DEVICE_NAME_RESPONSE,
    DEVICE_STATE_DRIVING,
    FIRESTAR_URL,
    GALAXY_STATUS_RESPONSE,
    SOFTWARE_STATUS_RESPONSE,
    SYSTEM_SUMMARY_NORMAL,
    VALID_SLUG,
)


class _FakeStream:
    def __init__(self, data: bytes) -> None:
        self._data = data

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        for idx in range(0, len(self._data), size):
            yield self._data[idx : idx + size]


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
        set_cookie_headers: tuple[str, ...] = (),
        content_length: str | None = None,
        location: str | None = None,
        retry_after: str | None = None,
    ) -> None:
        self.status = status
        self._json_data = json_data
        self._body_bytes = body_bytes or b""
        self.content = _FakeStream(self._body_bytes)
        self.cookies: SimpleCookie[str] = SimpleCookie()
        for k, v in (cookies or {}).items():
            self.cookies[k] = v

        class _Headers:
            def __init__(
                self,
                ct: str,
                cl: str | None,
                loc: str | None,
                ra: str | None,
                sc: tuple[str, ...],
            ) -> None:
                self._ct = ct
                self._cl = cl
                self._loc = loc
                self._ra = ra
                self._sc = sc

            def get(self, key: str, default: str = "") -> str:
                low = key.lower()
                if low == "content-type":
                    return self._ct
                if low == "content-length" and self._cl is not None:
                    return self._cl
                if low == "location" and self._loc is not None:
                    return self._loc
                if low == "retry-after" and self._ra is not None:
                    return self._ra
                return default

            def getall(self, key: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
                if key.lower() == "set-cookie":
                    return self._sc
                return default

        self.headers = _Headers(
            content_type, content_length, location, retry_after, set_cookie_headers
        )

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    async def json(self, content_type: Any = None) -> Any:
        if self._json_data is None:
            raise ValueError("No JSON body")
        return self._json_data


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


def test_strict_host_tailscale_firestar_and_sentry_validation() -> None:
    """Verify strict host, Tailscale CGNAT, Firestar slug, and Sentry path validation."""
    assert normalize_firestar_slug(VALID_SLUG) == VALID_SLUG
    assert normalize_firestar_slug(FIRESTAR_URL) == VALID_SLUG
    with pytest.raises(ValueError):
        normalize_firestar_slug("https://galaxy.firestar.link/")
    with pytest.raises(ValueError):
        normalize_firestar_slug("https://example.com/AbCdEfGh12345678")

    # Tailscale enforces literal IPv4 in 100.64.0.0/10
    assert validate_tailscale_ipv4("100.64.12.34") == "100.64.12.34"
    for bad_ts in (
        "my-comma.tailnet.ts.net",
        "127.0.0.1",
        "169.254.169.254",
        "8.8.8.8",
        "https://100.64.12.34",
        "100.64.12.34:8082",
    ):
        with pytest.raises(ValueError):
            validate_tailscale_ipv4(bad_ts)

    # Local LAN rejects https://, userinfo, paths, ports, loopback, metadata, public IPs/domains
    assert normalize_local_host("galaxy.local") == "galaxy.local"
    assert normalize_local_host("192.168.1.50") == "192.168.1.50"
    assert normalize_local_host("10.0.0.5") == "10.0.0.5"
    for bad_local in (
        "https://ha.example.com",
        "user@evil.com",
        "192.168.1.5/foo?x=1",
        "192.168.1.5:8082",
        "127.0.0.1",
        "169.254.169.254",
        "8.8.8.8",
        "localhost",
        "example.com",
    ):
        with pytest.raises(ValueError):
            normalize_local_host(bad_local)

    # Sentry image params reject path traversal
    assert validate_sentry_image_params("0123456789abcdef0123456789abcdef", "wide") == (
        "0123456789abcdef0123456789abcdef",
        "wide",
    )
    with pytest.raises(ValueError):
        validate_sentry_image_params("../other/slug", "wide")
    with pytest.raises(ValueError):
        validate_sentry_image_params("0123456789abcdef0123456789abcdef", "../secret")

    # Firestar redacted_label never leaks slug
    ep = GalaxyEndpoint.from_firestar(VALID_SLUG)
    assert VALID_SLUG not in ep.redacted_label
    assert ep.mode == CONN_FIRESTAR
    assert GalaxyEndpoint.from_local("galaxy.local").mode == CONN_LOCAL
    assert GalaxyEndpoint.from_tailscale("100.100.10.2").mode == CONN_TAILSCALE


async def test_two_cars_real_aiohttp_dummy_cookie_jar_isolation() -> None:
    """Two clients on the same host using DummyCookieJar never overwrite each other's cookies."""
    seen_cookies: dict[str, list[str]] = {"car1": [], "car2": []}

    async def login_handler(request: web.Request) -> web.Response:
        car = request.match_info["car"]
        resp = web.json_response({"authenticated": True})
        resp.set_cookie("galaxy_session", f"cookie_{car}", path="/")
        return resp

    async def state_handler(request: web.Request) -> web.Response:
        car = request.match_info["car"]
        cookie = request.cookies.get("galaxy_session", "")
        seen_cookies[car].append(cookie)
        if cookie != f"cookie_{car}":
            return web.json_response({"error": "wrong car"}, status=401)
        return web.json_response({"state": "parked", "car": car})

    app = web.Application()
    app.router.add_post("/{car}/api/auth/login", login_handler)
    app.router.add_get("/{car}/api/device/state", state_handler)

    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    try:
        ep1 = GalaxyEndpoint(CONN_LOCAL, f"http://127.0.0.1:{port}/car1", f"http://127.0.0.1:{port}")
        ep2 = GalaxyEndpoint(CONN_LOCAL, f"http://127.0.0.1:{port}/car2", f"http://127.0.0.1:{port}")

        async with (
            aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as s1,
            aiohttp.ClientSession(cookie_jar=aiohttp.DummyCookieJar()) as s2,
        ):
            c1 = StarPilotGalaxyClient(s1, [ep1], password="pw1")
            c2 = StarPilotGalaxyClient(s2, [ep2], password="pw2")

            assert (await c1.async_get_device_state())["car"] == "car1"
            assert (await c2.async_get_device_state())["car"] == "car2"
            assert (await c1.async_get_device_state())["car"] == "car1"
            assert seen_cookies["car1"] == ["cookie_car1", "cookie_car1"]
            assert seen_cookies["car2"] == ["cookie_car2"]
    finally:
        await runner.cleanup()


async def test_firestar_gateway_auth_and_html_image_rejection() -> None:
    """Firestar auth sends galaxy_login_device cookie; HTML image response triggers reauth."""
    first_img = True

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        nonlocal first_img
        if method == "GET" and url == FIRESTAR_URL:
            return FakeResponse(
                200,
                content_type="text/html",
                cookies={"galaxy_login_device": VALID_SLUG},
            )
        if method == "POST" and url == "https://galaxy.firestar.link/_gateway/devices/auth":
            assert kwargs["allow_redirects"] is False
            assert kwargs["headers"]["Cookie"] == f"galaxy_login_device={VALID_SLUG}"
            return FakeResponse(302, cookies={"galaxy_session": f"{VALID_SLUG}:deadbeef"})
        if "/api/sentry/image/" in url:
            if first_img:
                first_img = False
                return FakeResponse(200, content_type="text/html", body_bytes=b"<form>Login</form>")
            return FakeResponse(200, content_type="image/jpeg", body_bytes=b"\xff\xd8\xffVALIDJPEG")
        raise AssertionError(f"Unexpected {method} {url}")

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
        password="secret",
    )
    jpg = await client.async_get_sentry_image("0123456789abcdef0123456789abcdef", "wide")
    assert jpg == b"\xff\xd8\xffVALIDJPEG"

    # Gateway 302 Location: /?error=comma-unreachable -> StarPilotConnectionError
    def unreachable_handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if method == "GET" and url == FIRESTAR_URL:
            return FakeResponse(200, content_type="text/html", cookies={"galaxy_login_device": VALID_SLUG})
        return FakeResponse(302, location="/?error=comma-unreachable")

    offline_client = StarPilotGalaxyClient(
        FakeSession(unreachable_handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
        password="secret",
    )
    with pytest.raises(StarPilotConnectionError, match="unreachable"):
        await offline_client.async_get_device_state()

    # Gateway 302 Location: /?error=invalid-password -> StarPilotAuthError
    def bad_pw_handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if method == "GET" and url == FIRESTAR_URL:
            return FakeResponse(200, content_type="text/html", cookies={"galaxy_login_device": VALID_SLUG})
        return FakeResponse(302, location="/?error=invalid-password")

    bad_pw_client = StarPilotGalaxyClient(
        FakeSession(bad_pw_handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
        password="wrong",
    )
    with pytest.raises(StarPilotAuthError):
        await bad_pw_client.async_get_device_state()

    # Oversized response is rejected
    def big_handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/api/auth/login"):
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": "t"})
        return FakeResponse(
            200,
            content_type="image/jpeg",
            body_bytes=b"\xff\xd8\xff" + b"0" * (MAX_IMAGE_BYTES + 10),
        )

    big_client = StarPilotGalaxyClient(
        FakeSession(big_handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_local("192.168.1.20")],
        password="pw",
    )
    with pytest.raises(StarPilotError, match="safety limit"):
        await big_client.async_capture_camera_snapshot("wide")


async def test_direct_login_forbids_redirects_and_requires_cookie() -> None:
    """Direct login sets allow_redirects=False and fails if 200 omits galaxy_session cookie."""

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        assert kwargs["allow_redirects"] is False
        return FakeResponse(200, json_data={"authenticated": True})

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_local("192.168.1.20")],
        password="pw",
    )
    with pytest.raises(StarPilotAuthError, match="session cookie"):
        await client.async_get_device_state()


async def test_failover_reads_only_no_post_replay_and_json_503_action_error() -> None:
    """GET fails over to secondary, POST never replays across endpoints, JSON 503 is ActionError."""
    calls: list[tuple[str, str]] = []

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse | Exception:
        calls.append((method, url))
        if url.endswith("/api/auth/login"):
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": "t"})
        if url.endswith("/api/software/status"):
            return FakeResponse(200, json_data=SOFTWARE_STATUS_RESPONSE)
        if url.endswith("/api/software/action"):
            return aiohttp.ClientConnectionError("timeout after send")
        if url.endswith("/api/cameras/snapshot"):
            return FakeResponse(503, json_data={"error": "Camera busy"})
        if url.startswith("http://galaxy.local:8082"):
            return aiohttp.ClientConnectionError("away from home")
        if method == "GET" and url == FIRESTAR_URL:
            return FakeResponse(200, content_type="text/html", cookies={"galaxy_login_device": VALID_SLUG})
        if url == "https://galaxy.firestar.link/_gateway/devices/auth":
            return FakeResponse(302, cookies={"galaxy_session": "remote"})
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

    # POST software action timeout does NOT replay to Firestar Link
    with pytest.raises(StarPilotConnectionError):
        await client.async_software_action("check")
    assert not any("firestar.link" in u for _, u in calls)

    # JSON 503 is treated as StarPilotActionError (not failover)
    with pytest.raises(StarPilotActionError, match="Camera busy"):
        await client.async_capture_camera_snapshot("wide")

    # GET fails over cleanly to Firestar Link
    state = await client.async_get_device_state()
    assert state["state"] == "driving"
    assert client.active_endpoint.mode == CONN_FIRESTAR


async def test_validate_connection_checks_fallback_and_handles_bad_json() -> None:
    """validate_fallback=True surfaces unreachable fallback; malformed JSON becomes StarPilotError."""

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse | Exception:
        if url.endswith("/api/auth/login"):
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": "t"})
        if url.startswith("http://galaxy.local:8082/api/galaxy/device-name"):
            return FakeResponse(200, json_data=DEVICE_NAME_RESPONSE)
        if url.startswith("http://galaxy.local:8082/api/galaxy/status"):
            return FakeResponse(200, json_data=GALAXY_STATUS_RESPONSE)
        if url.startswith("http://galaxy.local:8082/api/software/status"):
            return FakeResponse(200, json_data=SOFTWARE_STATUS_RESPONSE)
        if url.startswith("http://galaxy.local:8082/api/system/summary"):
            return FakeResponse(200, json_data=SYSTEM_SUMMARY_NORMAL)
        if "firestar.link" in url:
            return aiohttp.ClientConnectionError("fallback offline")
        if url.endswith("/api/navigation/status"):
            return FakeResponse(200, json_data=None)  # triggers ValueError in json()
        raise AssertionError(f"Unexpected {method} {url}")

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [
            GalaxyEndpoint.from_local("galaxy.local", 8082),
            GalaxyEndpoint.from_firestar(FIRESTAR_URL),
        ],
        password="pw",
    )
    with pytest.raises(StarPilotConnectionError, match="Fallback endpoint"):
        await client.async_validate_connection(validate_fallback=True)

    with pytest.raises(StarPilotError, match="Malformed JSON"):
        await client.async_get_navigation_status()


async def test_firestar_offline_503_json_is_connection_error_and_updater_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Firestar 503 'cannot be reached' raises StarPilotConnectionError; updater warms & retries."""
    from unittest.mock import AsyncMock

    monkeypatch.setattr("custom_components.starpilot.api.asyncio.sleep", AsyncMock())
    sw_post_attempts = 0

    def handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        nonlocal sw_post_attempts
        if url.endswith("/api/auth/login"):
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": "t"})
        if url.endswith("/api/device/state"):
            return FakeResponse(
                503,
                json_data={"error": "Your comma cannot be reached. Check your connection and try again."},
            )
        if url.endswith("/api/software/status"):
            return FakeResponse(200, json_data=SOFTWARE_STATUS_RESPONSE)
        if url.endswith("/api/software/action"):
            sw_post_attempts += 1
            if sw_post_attempts == 1:
                return FakeResponse(409, json_data={"error": "Getting the updater ready…"})
            return FakeResponse(200, json_data={"ok": True})
        raise AssertionError(f"Unexpected {method} {url}")

    client = StarPilotGalaxyClient(
        FakeSession(handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_local("192.168.1.20")],
        password="pw",
    )

    with pytest.raises(StarPilotConnectionError, match="cannot be reached"):
        await client.async_get_device_state()

    res = await client.async_software_action("check")
    assert res == {"ok": True}
    assert sw_post_attempts == 2


async def test_edge_cookie_unreachable_429_bounded_json_and_vehicle_mismatch() -> None:
    """Verify H1 edge-cookie guard, M2 429/JSON cap, M3 bad Set-Cookie, and H5 vehicle mismatch."""
    # Edge cookie (__cf_bm) on unreachable redirect must NOT be treated as valid session
    def cf_unreachable_handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if method == "GET" and url == FIRESTAR_URL:
            return FakeResponse(200, content_type="text/html", cookies={"galaxy_login_device": VALID_SLUG})
        return FakeResponse(
            302,
            location="/?error=comma-unreachable",
            cookies={"__cf_bm": "edge_cookie_not_session"},
            set_cookie_headers=("bad=[cookie",),
        )

    cf_client = StarPilotGalaxyClient(
        FakeSession(cf_unreachable_handler),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_firestar(FIRESTAR_URL)],
        password="secret",
    )
    with pytest.raises(StarPilotConnectionError, match="unreachable"):
        await cf_client.async_get_device_state()

    # HTTP 429 parses Retry-After into StarPilotRateLimitError; oversized JSON is rejected
    def rate_and_big_json(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/api/auth/login"):
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": "t"})
        if url.endswith("/api/device/state"):
            return FakeResponse(429, retry_after="45")
        if url.endswith("/api/system/summary"):
            return FakeResponse(200, body_bytes=b"{" + b" " * (MAX_JSON_BYTES + 10) + b"}")
        raise AssertionError(f"Unexpected {method} {url}")

    rl_client = StarPilotGalaxyClient(
        FakeSession(rate_and_big_json),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_local("192.168.1.20")],
        password="pw",
    )
    with pytest.raises(StarPilotRateLimitError) as rl_exc:
        await rl_client.async_get_device_state()
    assert rl_exc.value.retry_after == 45.0

    with pytest.raises(StarPilotError, match="safety limit"):
        await rl_client.async_get_system_summary()

    # Passwordless LAN 401 -> /api/auth/session HTTP 500 is connection error, not permanent auth error
    def lan_session_500(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/api/auth/session"):
            return FakeResponse(500)
        return FakeResponse(401)

    lan_500 = StarPilotGalaxyClient(
        FakeSession(lan_session_500),  # type: ignore[arg-type]
        [GalaxyEndpoint.from_local("192.168.1.20")],
        password="",
    )
    with pytest.raises(StarPilotConnectionError):
        await lan_500.async_get_device_state()

    # Primary & fallback pointing to different cars raises StarPilotEndpointMismatchError
    other_slug = "ZzYyXxWw98765432"

    def mismatch_handler(method: str, url: str, kwargs: dict[str, Any]) -> FakeResponse:
        if url.endswith("/api/auth/login"):
            return FakeResponse(200, json_data={"authenticated": True}, cookies={"galaxy_session": "t"})
        if method == "GET" and url == f"https://galaxy.firestar.link/{other_slug}":
            return FakeResponse(200, content_type="text/html", cookies={"galaxy_login_device": other_slug})
        if url == "https://galaxy.firestar.link/_gateway/devices/auth":
            return FakeResponse(302, cookies={"galaxy_session": "remote"})
        if url.endswith("/api/galaxy/device-name"):
            return FakeResponse(200, json_data=DEVICE_NAME_RESPONSE)
        if url.startswith("http://galaxy.local:8082/api/galaxy/status"):
            return FakeResponse(200, json_data=GALAXY_STATUS_RESPONSE)
        if url.endswith("/api/galaxy/status"):
            return FakeResponse(
                200,
                json_data={"url": f"https://galaxy.firestar.link/{other_slug}"},
            )
        return FakeResponse(200, json_data={})

    mismatch_client = StarPilotGalaxyClient(
        FakeSession(mismatch_handler),  # type: ignore[arg-type]
        [
            GalaxyEndpoint.from_local("galaxy.local", 8082),
            GalaxyEndpoint.from_firestar(other_slug),
        ],
        password="pw",
    )
    with pytest.raises(StarPilotEndpointMismatchError):
        await mismatch_client.async_validate_connection(validate_fallback=True)
