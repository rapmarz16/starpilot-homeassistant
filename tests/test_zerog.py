"""Strict contract tests for StarPilot ZeroG module, catalog integrity, and HA ZeroG push."""

from __future__ import annotations

import ast
import errno
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import importlib.util
import json
from pathlib import Path
import re
import subprocess
import sys
import threading
import time
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.starpilot.api import (
    GalaxyEndpoint,
    StarPilotActionError,
    StarPilotAuthError,
    StarPilotConnectionError,
)
from custom_components.starpilot.button import BUTTON_DESCRIPTIONS, StarPilotButton
from custom_components.starpilot.camera import CAMERA_DESCRIPTIONS, StarPilotParkedCamera
from custom_components.starpilot.config_flow import (
    StarPilotConfigFlow,
    build_endpoints_from_data,
)
from custom_components.starpilot.const import (
    CONF_CONNECTION_MODE,
    CONF_DEVICE_NAME,
    CONF_FALLBACK_FIRESTAR_URL,
    CONF_FALLBACK_HOST,
    CONF_FALLBACK_MODE,
    CONF_FALLBACK_PORT,
    CONF_PASSWORD,
    CONF_WEBHOOK_ID,
    CONN_FIRESTAR,
    CONN_LOCAL,
    CONN_ZEROG,
    DOMAIN,
    FALLBACK_NONE,
    MAX_WEBHOOK_BYTES,
    STATE_DRIVING,
    STATE_PARKED,
    ZEROG_PROTOCOL_TAG,
)
from custom_components.starpilot.coordinator import StarPilotDataUpdateCoordinator
from custom_components.starpilot.device_tracker import StarPilotDeviceTracker
from custom_components.starpilot.diagnostics import async_get_config_entry_diagnostics
from custom_components.starpilot.image import StarPilotLatestSentryImage
from custom_components.starpilot.sensor import SENSOR_DESCRIPTIONS, StarPilotSensor
from custom_components.starpilot.webhook import (
    _handle_zerog_webhook,
    async_register_zerog_webhook,
    async_unregister_zerog_webhook,
)

from .fixtures import (
    CRASH_REPORTS_RESPONSE,
    DRIVE_STATS_RESPONSE,
    FIRESTAR_URL,
    SENTRY_EVENTS_RESPONSE,
    SYSTEM_SUMMARY_NORMAL,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
SERVICE_PATH = REPO_ROOT / "modules" / "home-assistant" / "files" / "extension" / "service.py"
MANIFEST_PATH = REPO_ROOT / "modules" / "home-assistant" / "module.json"
CATALOG_PATH = REPO_ROOT / "zerog.json"

_ZEROG_RESERVED_RE = re.compile(
    rb"driverMonitoring|driverStateV2|dmonitoring|driver_monitor|DriverStatus|faceDetected|"
    rb"awarenessStatus|ConnectProvider|STARPILOT_CLOUD|STARPILOT_ZEROG|[.]cloud-provider|"
    rb"/starpilot/connect|AthenadUploadQueue|networkMetered|AlwaysOnDM|DriverCamera|"
    rb"MonitoringMode|DriverDistracted",
    re.I,
)


def _load_zerog_service_module():
    """Load ZeroG service.py without writing __pycache__ bytecode into modules/."""
    prev = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        spec = importlib.util.spec_from_file_location("starpilot_zerog_service_test", SERVICE_PATH)
        assert spec is not None and spec.loader is not None
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.dont_write_bytecode = prev


def test_zerog_catalog_manifest_hashes_and_policy_compliance() -> None:
    """zerog.json matches catalog.py --emit, LF line endings, hashes, settings, and ZeroG policy."""
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    ha_manifest = json.loads(
        (REPO_ROOT / "custom_components" / "starpilot" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )

    # Emitted catalog matches committed zerog.json byte-for-byte
    emitted = subprocess.check_output([sys.executable, str(REPO_ROOT / "catalog.py"), "--emit"])
    assert emitted == CATALOG_PATH.read_bytes()

    assert manifest["id"] == "home-assistant"
    assert manifest["version"] == ha_manifest["version"]
    assert manifest["experimental"] is True
    assert "issues" not in manifest
    assert "base" not in manifest and "requires" not in manifest
    assert catalog["format"] >= 12
    assert catalog["name"] == "StarPilot Home Assistant"

    # Settings invariants: pushInterval aligns to period=15; software updates opt-in default False
    settings_by_id = {s["id"]: s for s in manifest["settings"]}
    assert settings_by_id["pushInterval"]["min"] == 15
    assert settings_by_id["pushInterval"]["step"] == 15
    assert settings_by_id["allowSoftwareUpdates"]["default"] is False
    assert manifest["extension"]["service"]["period"] == 15

    # Every file entry matches exact on-disk size/SHA-256 and contains no __pycache__/.pyc
    pkg = catalog["modules"][0]
    files_dir = MANIFEST_PATH.parent / "files"
    for entry in pkg["files"]:
        assert "__pycache__" not in entry["path"]
        assert not entry["path"].endswith(".pyc")
        raw = (files_dir / entry["path"]).read_bytes()
        assert entry["size"] == len(raw)
        assert entry["sha256"] == hashlib.sha256(raw).hexdigest()

    # service.py uses LF line endings, defines undecorated handle(event, data, context), zero RESERVED terms
    service_bytes = SERVICE_PATH.read_bytes()
    assert b"\r\n" not in service_bytes
    assert not _ZEROG_RESERVED_RE.search(service_bytes)
    tree = ast.parse(service_bytes)
    handles = [
        fn
        for fn in tree.body
        if isinstance(fn, ast.FunctionDef) and fn.name == "handle"
    ]
    assert len(handles) == 1
    fn = handles[0]
    assert not fn.decorator_list
    assert len(fn.args.posonlyargs + fn.args.args) == 3
    assert not fn.args.kwonlyargs


def test_zerog_service_strict_galaxy_contract_privacy_acks_and_quota() -> None:
    """Exercise service.py against a strict Galaxy mock enforcing session cookies, Origin, real routes, privacy, and safety."""
    svc = _load_zerog_service_module()

    received_webhooks: list[dict[str, Any]] = []
    received_galaxy_posts: list[tuple[str, dict[str, Any]]] = []
    server_state: dict[str, Any] = {
        "webhook_mode": "ok",  # "ok" | "empty_200"
        "next_commands": [
            {
                "id": "cmd_nav",
                "action": "send_destination",
                "name": "Home",
                "latitude": 37.7749,
                "longitude": -122.4194,
            },
            {
                "id": "cmd_sentry",
                "action": "set_sentry_alert",
                "alert": "motion",
                "enabled": False,
            },
            {
                "id": "cmd_sw_blocked",
                "action": "update",
                "branch": "evil-branch",
            },
        ],
    }

    class _StrictHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(
            self,
            status: int,
            payload: dict[str, Any] | None,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            body = b"" if payload is None else json.dumps(payload).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                self.wfile.write(body)

        def _has_session(self) -> bool:
            return "galaxy_session=loopback_tok" in (self.headers.get("Cookie") or "")

        def do_GET(self) -> None:
            if self.path == "/api/auth/session":
                self._send_json(
                    200,
                    {"authenticated": True},
                    {"Set-Cookie": "galaxy_session=loopback_tok; Path=/; HttpOnly"},
                )
                return
            if not self._has_session():
                self._send_json(401, {"error": "auth_required"})
                return
            path_only = self.path.split("?", 1)[0]
            if path_only == "/api/device/name":
                self._send_json(404, {"error": "wrong_route"})
                return
            routes = {
                "/api/device/state": {"state": "driving", "maxAgeMs": 500},
                "/api/system/summary": SYSTEM_SUMMARY_NORMAL,
                "/api/navigation/status": {
                    "status": "guiding",
                    "revision": 7,
                    "destination": {"name": "Secret Home", "latitude": 43.7, "longitude": -79.4},
                    "location": {"latitude": 43.71, "longitude": -79.41, "accuracy": 5},
                    "recent": [{"name": "Private Place"}],
                },
                "/api/galaxy/device-name": {"name": "ZeroG Civic"},
                "/api/drives/stats": DRIVE_STATS_RESPONSE,
                "/api/software/status": {
                    "installed": {"version": "0.9.9", "branch": "testing"},
                    "updater": {"targetBranch": "testing"},
                },
                "/api/models/status": {"loadedId": "scarab"},
                "/api/maps/status": {"installed": True},
                "/api/maps/operation": {"state": "idle"},
                "/api/galaxy/status": {"paired": True},
                "/api/sentry/events": SENTRY_EVENTS_RESPONSE,
                "/api/sentry/notifications": {"alerts": {"motion": True, "battery": True}},
                "/api/crash-reports": {"reports": []},
            }
            if path_only not in routes:
                self._send_json(404, {"error": "not_found"})
                return
            self._send_json(200, routes[path_only])

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length) if length > 0 else b"{}"
            data = json.loads(raw.decode("utf-8"))

            if self.path.startswith("/api/webhook/"):
                received_webhooks.append(data)
                if server_state["webhook_mode"] == "empty_200":
                    self._send_json(200, None)
                    return
                reply: dict[str, Any] = {
                    "ok": True,
                    "protocol": ZEROG_PROTOCOL_TAG,
                    "timezone": "America/New_York",
                }
                if server_state["next_commands"]:
                    reply["commands"] = list(server_state["next_commands"])
                    server_state["next_commands"] = []
                self._send_json(200, reply)
                return

            # Strict Galaxy CSRF + session + schema checks
            if not self._has_session():
                self._send_json(401, {"error": "auth_required"})
                return
            origin = self.headers.get("Origin") or ""
            if origin != f"http://127.0.0.1:{self.server.server_address[1]}":
                self._send_json(403, {"error": "missing_origin"})
                return
            if self.path == "/api/navigation/action":
                if data.get("action") == "select":
                    assert data.get("revision") == 7
                    assert "destination" in data
                elif data.get("action") == "clear":
                    assert data.get("revision") == 7
                else:
                    self._send_json(400, {"error": "bad_nav_action"})
                    return
            elif self.path == "/api/sentry/notifications":
                assert data.get("action") == "setAlert"
                assert data.get("alert") in ("motion", "battery")
                assert isinstance(data.get("enabled"), bool)
            elif self.path == "/api/software/action":
                assert data.get("action") in ("check", "update", "install")
            else:
                self._send_json(404, {"error": "unknown_post"})
                return
            received_galaxy_posts.append((self.path, data))
            self._send_json(200, {"ok": True})

    server = ThreadingHTTPServer(("127.0.0.1", 0), _StrictHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    bridge = svc._HomeAssistantBridge(galaxy_host="127.0.0.1", galaxy_port=port)
    try:
        # H7: Public plaintext HTTP rejected; LAN HTTP and public HTTPS accepted
        assert svc._valid_webhook_url("http://public.example.com/api/webhook/abc")[0] is None
        assert svc._valid_webhook_url("https://public.example.com/api/webhook/abc")[0] is not None
        assert svc._valid_webhook_url("http://192.168.1.10:8123/api/webhook/abc")[0] is not None
        assert svc._valid_webhook_url("https://[bad-url")[0] is None  # M3: no crash

        class _Ctx:
            def __init__(self, settings: dict[str, Any], webhook_url: str) -> None:
                self.settings = settings
                self._secrets = {"webhookUrl": webhook_url, "galaxyPassword": ""}
                self.secret_reads = 0

            def secret(self, key: str) -> str | None:
                self.secret_reads += 1
                return self._secrets.get(key)

        ctx = _Ctx(
            {
                "pushInterval": 30,
                "parkedInterval": 600,
                "sendLocation": True,
                "sendGalaxyStats": True,
                "allowRemoteActions": True,
                "allowSoftwareUpdates": False,
            },
            f"http://127.0.0.1:{port}/api/webhook/test123",
        )

        # H4: Startup before power/onroad reports vehicle_state="unknown" (never fakes "parked")
        # M3: NaN values in ZeroG streams are sanitized cleanly
        bridge.ingest("power", {"memoryUsagePercent": float("nan"), "freeSpacePercent": 40.0}, ctx)
        bridge.ingest("startup", {}, ctx)
        deadline = time.monotonic() + 3.0
        while len(received_webhooks) < 2 and time.monotonic() < deadline:
            time.sleep(0.05)

        assert len(received_webhooks) >= 2
        first = received_webhooks[0]
        assert first["vehicle_state"] == "unknown"
        assert "driving" not in first
        assert first["power"]["memoryUsagePercent"] is None  # NaN sanitized
        assert first["galaxy"]["device_name"] == "ZeroG Civic"

        # Strict Galaxy nav select + Sentry setAlert executed with real contract; software update blocked!
        assert any(
            p == "/api/navigation/action" and d["action"] == "select" and d["revision"] == 7
            for p, d in received_galaxy_posts
        )
        assert any(
            p == "/api/sentry/notifications" and d == {"action": "setAlert", "alert": "motion", "enabled": False}
            for p, d in received_galaxy_posts
        )
        assert not any(p == "/api/software/action" for p, _ in received_galaxy_posts)

        # Followup push delivered command_results acks (including rejected software update)
        followup = received_webhooks[1]
        results_by_id = {r["id"]: r for r in followup.get("command_results", [])}
        assert results_by_id["cmd_nav"]["ok"] is True
        assert results_by_id["cmd_sentry"]["ok"] is True
        assert results_by_id["cmd_sw_blocked"]["ok"] is False
        assert results_by_id["cmd_sw_blocked"]["error"] == "software_updates_disabled"

        # M3: Secret caching avoids disk reads on rapid location events
        reads_before = ctx.secret_reads
        for _ in range(5):
            bridge.ingest(
                "location",
                {"latitude": 37.5, "longitude": -122.2, "hasFix": True, "horizontalAccuracy": 8},
                ctx,
            )
        assert ctx.secret_reads == reads_before

        # H1: sendLocation=False WITH sendGalaxyStats=True strips ALL coordinates & destination from navigation_status!
        ctx_private = _Ctx(
            {
                "pushInterval": 30,
                "parkedInterval": 600,
                "sendLocation": False,
                "sendGalaxyStats": True,
                "allowRemoteActions": True,
                "allowSoftwareUpdates": False,
            },
            f"http://127.0.0.1:{port}/api/webhook/test123",
        )
        prev = len(received_webhooks)
        bridge.ingest("action", {"id": "sync_now"}, ctx_private)
        deadline = time.monotonic() + 3.0
        while len(received_webhooks) <= prev and time.monotonic() < deadline:
            time.sleep(0.05)
        priv_push = received_webhooks[-1]
        assert "location" not in priv_push
        nav_sent = priv_push["galaxy"]["navigation_status"]
        assert nav_sent == {"status": "guiding"}
        assert "43.7" not in json.dumps(priv_push)
        assert "Secret Home" not in json.dumps(priv_push)

        # H2: Empty HTTP 200 from HA (unknown webhook) is NOT reported as Connected!
        server_state["webhook_mode"] = "empty_200"
        prev = len(received_webhooks)
        bridge.ingest("action", {"id": "sync_now"}, ctx_private)
        deadline = time.monotonic() + 3.0
        while len(received_webhooks) <= prev and time.monotonic() < deadline:
            time.sleep(0.05)
        time.sleep(0.1)
        assert "Webhook not active" in bridge._status_text

        # M8: EDQUOT raised during loopback Galaxy call propagates and pauses bridge cleanly
        with patch.object(
            bridge._galaxy._pool,
            "request",
            side_effect=OSError(errno.EDQUOT, "Prime data limit reached"),
        ):
            bridge._backoff_until = 0.0
            bridge._pending_event = "sync_now"
            bridge._flush_once()
        assert "Prime" in bridge._status_text
    finally:
        bridge.stop()
        server.shutdown()
        server.server_close()


async def test_zerog_config_flow_default_cloudhook_and_fallback_password_retry() -> None:
    """ZeroG is default #1, uses independent unique_id, supports cloudhook, and never hides fallback password on retry."""
    hass = HomeAssistant()
    flow = StarPilotConfigFlow()
    flow.hass = hass

    step1 = await flow.async_step_user()
    mode_key = next(iter(step1["data_schema"].schema.keys()))
    assert mode_key.default() == CONN_ZEROG

    # Pure ZeroG creates independent unique_id (never leaks webhook_id prefix)
    step2 = await flow.async_step_user({CONF_CONNECTION_MODE: CONN_ZEROG})
    assert step2["step_id"] == "zerog"
    result = await flow.async_step_zerog(
        {CONF_DEVICE_NAME: "My ZeroG Car", CONF_FALLBACK_MODE: FALLBACK_NONE}
    )
    assert result["type"] == "create_entry"
    wid = result["data"][CONF_WEBHOOK_ID]
    assert len(wid) == 64
    uid = getattr(flow, "unique_id", None) or getattr(flow, "_unique_id", None)
    assert uid is not None
    assert wid[:8] not in uid
    assert build_endpoints_from_data(result["data"]) == []

    # M2: ZeroG + Firestar fallback keeps password input visible after invalid_auth retry!
    flow2 = StarPilotConfigFlow()
    flow2.hass = hass
    await flow2.async_step_user({CONF_CONNECTION_MODE: CONN_ZEROG})
    fb_step = await flow2.async_step_zerog(
        {CONF_DEVICE_NAME: "My Hybrid Car", CONF_FALLBACK_MODE: CONN_FIRESTAR}
    )
    assert fb_step["step_id"] == "fallback"
    with patch.object(flow2, "_async_probe", side_effect=StarPilotAuthError("bad pass")):
        retry_form = await flow2.async_step_fallback(
            {CONF_FALLBACK_FIRESTAR_URL: FIRESTAR_URL, CONF_PASSWORD: "wrong"}
        )
    assert retry_form["type"] == "form"
    assert retry_form["errors"]["base"] == "invalid_auth"
    retry_keys = {k.schema for k in retry_form["data_schema"].schema}
    assert CONF_PASSWORD in retry_keys  # No M2 deadlock!

    # Succeeding retry preserves user's custom ZeroG device name
    with patch.object(
        flow2,
        "_async_probe",
        return_value={"device_name": "StarPilot", "unique_id": "starpilot_AbCdEfGh12345678"},
    ):
        done = await flow2.async_step_fallback(
            {CONF_FALLBACK_FIRESTAR_URL: FIRESTAR_URL, CONF_PASSWORD: "correct"}
        )
    assert done["type"] == "create_entry"
    assert done["title"] == "My Hybrid Car"


async def test_ha_zerog_webhook_validation_hybrid_failover_queue_and_reconfigure_cleanup() -> None:
    """Verify strict webhook validation, MockRequest, hybrid failover, Sentry dedupe, native storage, L3, and H3."""
    hass = HomeAssistant()
    webhook_id = "f" * 64
    entry = ConfigEntry(
        entry_id="zg_entry",
        unique_id="starpilot_zerog_indep123",
        title="ZeroG Civic",
        data={
            CONF_CONNECTION_MODE: CONN_ZEROG,
            CONF_WEBHOOK_ID: webhook_id,
            CONF_DEVICE_NAME: "ZeroG Civic",
            CONF_FALLBACK_MODE: CONN_LOCAL,
            CONF_FALLBACK_HOST: "192.168.1.50",
            CONF_FALLBACK_PORT: 8082,
        },
    )
    failing_client = AsyncMock()
    ep_local = GalaxyEndpoint.from_local("192.168.1.50", 8082)
    failing_client.endpoints = [ep_local]
    failing_client.active_endpoint = ep_local
    failing_client.async_get_device_state = AsyncMock(
        side_effect=StarPilotConnectionError("LAN unreachable away from home")
    )
    failing_client.async_set_navigation_destination = AsyncMock(
        side_effect=StarPilotConnectionError("LAN unreachable")
    )
    failing_client.async_set_sentry_alert = AsyncMock(
        side_effect=StarPilotConnectionError("LAN unreachable")
    )

    coord = StarPilotDataUpdateCoordinator(hass, failing_client, entry)
    entry.runtime_data = coord
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coord
    async_register_zerog_webhook(hass, entry.entry_id, webhook_id, "ZeroG Civic")

    try:
        await coord.async_config_entry_first_refresh()
        assert coord.data.online is False

        # M1: HA Cloud MockRequest compatibility (only exposes .read(), no .content / .content_length)
        class _CloudMockRequest:
            def __init__(self, data: bytes) -> None:
                self._data = data

            async def read(self) -> bytes:
                return self._data

        # H7: Empty {} and NaN JSON are rejected with HTTP 400 (do NOT mark online or drain commands!)
        await coord.async_set_navigation_destination(
            name="Work", latitude=37.4, longitude=-122.1, address="123 Main"
        )
        # H6: Both motion AND battery Sentry toggles coexist in queue (no dedupe collision!)
        assert await coord.async_set_sentry_alert("motion", False) == {}
        assert await coord.async_set_sentry_alert("battery", True) == {}

        r_empty = await _handle_zerog_webhook(hass, webhook_id, _CloudMockRequest(b"{}"))  # type: ignore[arg-type]
        assert r_empty.status == 400
        assert coord.data.online is False

        r_nan = await _handle_zerog_webhook(
            hass,
            webhook_id,
            _CloudMockRequest(b'{"schema_version":1,"source":"zerog","location":{"latitude":NaN,"longitude":0}}'),  # type: ignore[arg-type]
        )
        assert r_nan.status == 400
        assert coord.data.online is False

        # Valid push over Cloud MockRequest succeeds with protocol ack and delivers ALL 3 commands!
        valid_payload = {
            "schema_version": 1,
            "source": "zerog",
            "event": "onroad",
            "vehicle_state": STATE_DRIVING,
            "driving": True,
            "config": {"push_interval": 30, "parked_interval": 1200},
            "power": {"started": True, "freeSpacePercent": 35.0, "memoryUsagePercent": 42.5},
            "location": {
                "latitude": 37.3861,
                "longitude": -122.0839,
                "horizontalAccuracy": 6,
                "bearingDeg": 90.0,
            },
        }
        resp = await _handle_zerog_webhook(
            hass, webhook_id, _CloudMockRequest(json.dumps(valid_payload).encode("utf-8"))  # type: ignore[arg-type]
        )
        assert resp.status == 200
        reply = json.loads(resp.body.decode("utf-8"))
        assert reply["ok"] is True
        assert reply["protocol"] == ZEROG_PROTOCOL_TAG
        actions = [(c["action"], c.get("alert")) for c in reply["commands"]]
        assert ("send_destination", None) in actions
        assert ("set_sentry_alert", "motion") in actions
        assert ("set_sentry_alert", "battery") in actions

        # M9: Native storage updates on every push without fabricating 100.0 GiB; device_state stays synced!
        assert coord.data.device_state["state"] == STATE_DRIVING
        storage_desc = next(d for d in SENSOR_DESCRIPTIONS if d.key == "storage_used_percent")
        storage_sensor = StarPilotSensor(coord, storage_desc)
        assert storage_sensor.native_value == 65.0
        assert storage_sensor.extra_state_attributes is None  # No fabricated 100 GiB!

        valid_payload["power"]["freeSpacePercent"] = 20.0
        valid_payload["command_results"] = [{"id": c["id"], "ok": True} for c in reply["commands"]]
        resp2 = await _handle_zerog_webhook(
            hass, webhook_id, _CloudMockRequest(json.dumps(valid_payload).encode("utf-8"))  # type: ignore[arg-type]
        )
        assert resp2.status == 200
        assert "commands" not in json.loads(resp2.body.decode("utf-8"))  # All acked!
        assert storage_sensor.native_value == 80.0

        # H5: Pressing Refresh or running update tick when LAN fallback is unreachable keeps live ZeroG car ONLINE!
        await coord.async_request_full_refresh()
        await coord._async_update_data()
        assert coord.data.online is True
        assert coord.data.vehicle_state == STATE_DRIVING

        # M5: Fallback auth error in ZeroG mode does NOT raise ConfigEntryAuthFailed!
        coord._last_zerog_push_mono = None
        failing_client.async_get_device_state = AsyncMock(
            side_effect=StarPilotAuthError("stale fallback pass")
        )
        await coord._async_update_data()  # Must not raise!

        # M6: Driving staleness is short (180s), parked staleness tracks ZeroG parked_interval (1.5x, min 180s)
        coord._cached.vehicle_state = STATE_DRIVING
        assert coord.zerog_stale_timeout == 180.0
        coord._cached.vehicle_state = STATE_PARKED
        assert coord.zerog_stale_timeout == 1800.0
        # Short ZeroG parked_interval is honored directly (not clamped by unused polling parked_scan_interval)
        coord._zerog_parked_interval = 120
        assert coord.zerog_stale_timeout == 180.0
        coord._zerog_parked_interval = 1200

        # Oversized payload rejected with 413
        big_resp = await _handle_zerog_webhook(
            hass, webhook_id, _CloudMockRequest(b"x" * (MAX_WEBHOOK_BYTES + 1))  # type: ignore[arg-type]
        )
        assert big_resp.status == 413

        # L3: Pure ZeroG hides capture_wide_snapshot button and latest_sentry_photo image as unavailable
        pure_coord = StarPilotDataUpdateCoordinator(hass, None, entry)
        await pure_coord.async_config_entry_first_refresh()
        pure_coord.data.online = True
        pure_coord.data.vehicle_state = STATE_PARKED
        pure_coord.data.sentry_events = SENTRY_EVENTS_RESPONSE
        cap_desc = next(d for d in BUTTON_DESCRIPTIONS if d.key == "capture_wide_snapshot")
        assert StarPilotButton(pure_coord, cap_desc).available is False
        sentry_img = StarPilotLatestSentryImage(hass, pure_coord)
        assert sentry_img.available is False
        assert sentry_img.image_last_updated is None
        with pytest.raises(HomeAssistantError, match="direct fallback"):
            await StarPilotParkedCamera(pure_coord, CAMERA_DESCRIPTIONS[0]).async_capture_snapshot()

        # Device tracker reads ZeroG GPS cleanly
        tracker = StarPilotDeviceTracker(coord)
        assert tracker.latitude == 37.3861
        assert tracker.longitude == -122.0839

        # Diagnostics redacts webhook_id
        diag = await async_get_config_entry_diagnostics(hass, entry)
        assert diag["entry"]["data"][CONF_WEBHOOK_ID] == "**REDACTED**"
        assert webhook_id not in json.dumps(diag)

        # H3: If entry reconfigures away from ZeroG, webhook rejects pushes even before unload completes
        entry.data = {CONF_CONNECTION_MODE: CONN_LOCAL}
        r_after_reconf = await _handle_zerog_webhook(
            hass, webhook_id, _CloudMockRequest(json.dumps(valid_payload).encode("utf-8"))  # type: ignore[arg-type]
        )
        assert r_after_reconf.status == 404
    finally:
        async_unregister_zerog_webhook(hass, webhook_id)


async def test_zerog_pass2_regressions_prime_budget_projections_safety_and_cloudhook() -> None:
    """Cover Pass 2 findings: 24h Prime budget, Sentry/crash projections, 409 warmup, POST no-replay, H5-H9, M1-M6."""
    import http.client
    import types

    svc = _load_zerog_service_module()

    # B3: Simulate 24h parked Prime meter budget (4,096 B per connect, Galaxy closes idle after 4s)
    # 96 native heartbeats/day (900s default) + 24 hourly parked 12V/Sentry snapshots (4 GETs on 1 keep-alive conn)
    native_heartbeat_bytes = len(
        svc._fit_payload_to_budget(
            {
                "schema_version": 1,
                "source": "zerog",
                "module_version": svc.MODULE_VERSION,
                "event": "heartbeat",
                "timestamp": 1735500000.0,
                "vehicle_state": "parked",
                "driving": False,
                "accept_commands": True,
                "config": {"push_interval": 30, "parked_interval": 900, "allow_software_updates": False},
                "power": {"started": False, "freeSpacePercent": 40.0, "memoryUsagePercent": 35.0},
            }
        )
    )
    # Meter charge per outbound push: 4096 connect + headers/body + reply (~500 B)
    daily_webhook_bytes = 96 * (4096 + native_heartbeat_bytes + 500)
    # Meter charge per hourly loopback burst: 1 connect (4096) + 4 GETs over keep-alive (~3500 B total)
    daily_loopback_bytes = 24 * (4096 + 3500)
    assert (daily_webhook_bytes + daily_loopback_bytes) < (1024 * 1024)  # Safely under 1 MiB/day!

    # H1: Projected Sentry & Crash payloads work directly with real HA SENSOR_DESCRIPTIONS!
    proj_crashes = svc._project_crash_reports(CRASH_REPORTS_RESPONSE)
    many_sentry = {
        "storageBytes": 42000,
        "capacity": 200,
        "events": [
            {
                "eventId": f"evt_{i}",
                "kind": "alarm" if i % 3 == 0 else "warning",
                "systemTimeMs": 1735500000000 + i * 1000,
                "images": ["wide"],
                "simulated": False,
            }
            for i in range(18)
        ],
    }
    proj_sentry = svc._project_sentry_events(many_sentry)
    assert len(proj_sentry["events"]) == 12
    assert proj_sentry["totalCount"] == 18
    assert proj_sentry["alarmCount"] == 6
    assert proj_sentry["warningCount"] == 12

    hass = HomeAssistant()
    wid = "b" * 64
    entry = ConfigEntry(
        entry_id="p2_entry",
        unique_id="starpilot_zerog_p2test01",
        title="Pass2 Car",
        data={
            CONF_CONNECTION_MODE: CONN_ZEROG,
            CONF_WEBHOOK_ID: wid,
            CONF_DEVICE_NAME: "Pass2 Car",
            CONF_FALLBACK_MODE: CONN_LOCAL,
            CONF_FALLBACK_HOST: "192.168.1.99",
            CONF_FALLBACK_PORT: 8082,
        },
    )
    direct_client = AsyncMock()
    ep = GalaxyEndpoint.from_local("192.168.1.99", 8082)
    direct_client.endpoints = [ep]
    direct_client.active_endpoint = ep
    direct_client.async_set_navigation_destination = AsyncMock(return_value={})
    direct_client.async_get_navigation_status = AsyncMock(return_value={"status": "guiding"})
    coord = StarPilotDataUpdateCoordinator(hass, direct_client, entry)
    entry.runtime_data = coord
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = coord
    async_register_zerog_webhook(hass, entry.entry_id, wid, "Pass2 Car")

    try:
        coord.async_handle_zerog_push(
            {
                "schema_version": 1,
                "source": "zerog",
                "event": "offroad",
                "vehicle_state": STATE_PARKED,
                "driving": False,
                "config": {"push_interval": 30, "parked_interval": 900, "allow_software_updates": False},
                "galaxy": {
                    "device_state": {"state": None, "maxAgeMs": 100},
                    "system_summary": SYSTEM_SUMMARY_NORMAL,
                    "crash_reports": proj_crashes,
                    "sentry_events": proj_sentry,
                },
            }
        )
        sensors = {d.key: StarPilotSensor(coord, d) for d in SENSOR_DESCRIPTIONS}
        assert sensors["crash_report_count"].native_value == CRASH_REPORTS_RESPONSE["reportCount"]
        assert sensors["sentry_event_count"].native_value == 18
        assert sensors["sentry_event_count"].extra_state_attributes["alarms"] == 6
        assert sensors["latest_sentry_event"].native_value == "warning"
        assert sensors["latest_sentry_event"].extra_state_attributes["event_id"] == "evt_17"

        # M6: device_state["state"] normalized even when galaxy.device_state.state was None;
        # subsequent native storage supersedes older Galaxy storage without stale GiB attrs!
        assert coord.data.device_state["state"] == STATE_PARKED
        coord.async_handle_zerog_push(
            {
                "schema_version": 1,
                "source": "zerog",
                "event": "heartbeat",
                "vehicle_state": STATE_PARKED,
                "power": {"started": False, "freeSpacePercent": 15.0},
            }
        )
        assert sensors["storage_used_percent"].native_value == 85.0
        assert sensors["storage_used_percent"].extra_state_attributes is None

        # H5: accept_commands=False does NOT drain queued commands, and >8 commands stay queued!
        for idx in range(10):
            coord.queue_zerog_command({"action": f"custom_{idx}"})
        assert (
            coord.async_handle_zerog_push(
                {
                    "schema_version": 1,
                    "source": "zerog",
                    "event": "action_followup",
                    "accept_commands": False,
                    "vehicle_state": STATE_PARKED,
                }
            )
            == []
        )
        first_batch = coord.async_handle_zerog_push(
            {
                "schema_version": 1,
                "source": "zerog",
                "event": "heartbeat",
                "accept_commands": True,
                "vehicle_state": STATE_PARKED,
            }
        )
        assert len(first_batch) == 8
        second_batch = coord.async_handle_zerog_push(
            {
                "schema_version": 1,
                "source": "zerog",
                "event": "heartbeat",
                "accept_commands": True,
                "vehicle_state": STATE_PARKED,
            }
        )
        assert len(second_batch) == 2

        # H6: Successful direct command purges stale queued ZeroG command with same dedupe key!
        coord.queue_zerog_command(
            {"action": "send_destination", "name": "Stale", "latitude": 1.0, "longitude": 1.0}
        )
        await coord.async_set_navigation_destination(name="Fresh", latitude=2.0, longitude=2.0)
        assert coord.drain_zerog_commands() == []

        # H7: Hybrid direct OTA blocked when ZeroG allow_software_updates is False!
        with pytest.raises(StarPilotActionError, match="disabled in ZeroG"):
            await coord.async_software_action("update", branch="testing")

        # H8: Expired ZeroG push + fallback StarPilotAuthError marks vehicle OFFLINE (not stuck online!)
        coord._last_zerog_push_mono = time.monotonic() - (coord.zerog_stale_timeout + 60)
        direct_client.async_get_device_state = AsyncMock(
            side_effect=StarPilotAuthError("bad fallback pass")
        )
        await coord._async_update_data()
        assert coord.data.online is False

        # M3: Reject 1e309 (overflow -> inf) and boolean schema_version=True at webhook boundary
        class _Req:
            def __init__(self, raw: bytes) -> None:
                self._raw = raw

            async def read(self) -> bytes:
                return self._raw

        assert (
            await _handle_zerog_webhook(
                hass, wid, _Req(b'{"schema_version":true,"source":"zerog"}')  # type: ignore[arg-type]
            )
        ).status == 400
        assert (
            await _handle_zerog_webhook(
                hass, wid, _Req(b'{"schema_version":1,"source":"zerog","power":{"memoryUsagePercent":1e309}}')  # type: ignore[arg-type]
            )
        ).status == 400

        # H9: Reject dotless numeric/hex IPv4 aliases for plaintext HTTP
        assert svc._valid_webhook_url("http://134744072/api/webhook/x")[0] is None
        assert svc._valid_webhook_url("http://0x08080808/api/webhook/x")[0] is None
        assert svc._valid_webhook_url("http://172.32.0.1/api/webhook/x")[0] is None
        assert svc._valid_webhook_url("http://100.64.1.5:8123/api/webhook/x")[0] is not None

        # Fresh-boot monotonic regression (e.g., comma device or fresh Linux VM at uptime < 60s):
        # _bootstrap_session must NOT be gated by a 0.0 sentinel, and coordinator staleness works with negative offset.
        fresh_client = svc._LocalGalaxyClient("127.0.0.1", 8082)
        orig_monotonic = svc.time.monotonic
        try:
            svc.time.monotonic = lambda: 12.5
            called_auth: list[str] = []

            def _fake_auth_req(
                scheme: str, host: str, port: int, method: str, path: str, **kwargs: Any
            ) -> tuple[int, dict[str, Any], bytes]:
                called_auth.append(path)
                return 200, {}, b'{"authenticated": true}'

            fresh_client._pool.request = _fake_auth_req  # type: ignore[assignment]
            assert fresh_client._bootstrap_session(None) is True
            assert called_auth == ["/api/auth/session"]
        finally:
            svc.time.monotonic = orig_monotonic

        # H3: Software 409 warmup sleeps and succeeds on retry
        galaxy = svc._LocalGalaxyClient("127.0.0.1", 8082)
        sleeps: list[float] = []
        calls = iter(
            [
                (409, {"error": "Updater not ready yet"}),
                (200, {"ok": True}),
            ]
        )
        galaxy._get_json = lambda path, pwd: {"installed": {"branch": "testing"}, "updater": {"targetBranch": "testing"}}
        galaxy._request_json = lambda *a, **k: next(calls)
        ok_sw, err_sw = galaxy._software_action_with_warmup(
            "check", None, require_parked_12v=False, sleep_fn=sleeps.append
        )
        assert ok_sw is True and err_sw is None
        assert sleeps == [svc.SOFTWARE_CONFLICT_DELAY]

        # H4: _PersistentHttpPool does NOT auto-replay POST on RemoteDisconnected
        pool = svc._PersistentHttpPool(timeout=2.0, max_idle=3.0)
        attempts = {"n": 0}

        class _FakeConn:
            def request(self, *a, **k):
                attempts["n"] += 1

            def getresponse(self):
                raise http.client.RemoteDisconnected("dropped after execute")

            def close(self):
                pass

        pool._get_conn = lambda *a, **k: _FakeConn()
        with pytest.raises(http.client.RemoteDisconnected):
            pool.request("http", "127.0.0.1", 8082, "POST", "/api/x", headers={}, body=b"{}")
        assert attempts["n"] == 1  # Never replayed POST!

        # M5: Hard 380 KiB outbound cap guaranteed even with huge galaxy blobs
        huge = {
            "schema_version": 1,
            "source": "zerog",
            "event": "startup",
            "vehicle_state": "parked",
            "galaxy": {"system_summary": {"blob": "x" * 500_000}},
        }
        encoded = svc._fit_payload_to_budget(huge)
        assert len(encoded) <= svc.MAX_OUTBOUND_BYTES

        # H2 & M1: Failed push restores _pending_event & _force_heavy, and 15s tick tolerance works
        br = svc._HomeAssistantBridge()
        br._restore_failed_push("startup", True, [{"id": "c1", "ok": True}])
        assert br._pending_event == "startup"
        assert br._force_heavy is True
        assert br._pending_results == [{"id": "c1", "ok": True}]

        # M4: Authenticated Nabu Casa cloudhook creation and cleanup on abandoned flow
        fake_cloud = types.ModuleType("homeassistant.components.cloud")
        fake_cloud.async_is_logged_in = lambda _h: True
        fake_cloud.async_get_or_create_cloudhook = AsyncMock(
            return_value="https://hooks.nabu.casa/test-cloudhook-123"
        )
        fake_cloud.async_delete_cloudhook = AsyncMock()
        with patch.dict(sys.modules, {"homeassistant.components.cloud": fake_cloud}):
            cf = StarPilotConfigFlow()
            cf.hass = hass
            form = await cf.async_step_user({CONF_CONNECTION_MODE: CONN_ZEROG})
            assert form["description_placeholders"]["webhook_url"] == "https://hooks.nabu.casa/test-cloudhook-123"
            # User abandons flow -> async_remove deletes newly created cloudhook
            await cf.async_remove()
            fake_cloud.async_delete_cloudhook.assert_awaited_once()
    finally:
        async_unregister_zerog_webhook(hass, wid)
