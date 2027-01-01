"""ZeroG managed service that pushes StarPilot state directly to Home Assistant."""

from __future__ import annotations

import errno
import http.client
from http.cookies import SimpleCookie
from ipaddress import IPv4Address, IPv6Address, ip_address, ip_network
import json
import math
import re
import ssl
import threading
import time
from typing import Any
from urllib.parse import quote, urlsplit

MODULE_VERSION = "0.1.22"
SCHEMA_VERSION = 1
PROTOCOL_TAG = "sp_ha_bridge_v1"
LOCAL_GALAXY_HOST = "127.0.0.1"
LOCAL_GALAXY_PORT = 8082
HTTP_TIMEOUT = 5.0
LOCAL_TIMEOUT = 2.5
GALAXY_IDLE_TTL = 3.0  # StarPilot Galaxy closes idle sockets after 4s
WEBHOOK_IDLE_TTL = 15.0
MAX_RESPONSE_BYTES = 192 * 1024
MAX_OUTBOUND_BYTES = 380 * 1024
PRIME_BACKOFF_SECONDS = 1800.0
ERROR_BACKOFF_MAX = 300.0
POST_DRIVE_RETRY_DELAY = 25.0
MAX_POST_DRIVE_RETRIES = 4
PARKED_GALAXY_REFRESH_SECONDS = 3600.0  # Hourly parked 12V/Sentry check stays well within 1 MiB/day Prime budget
DRIVING_GALAXY_REFRESH_SECONDS = 300.0
MAX_COMMANDS_PER_REPLY = 8
SECRET_CACHE_TTL = 30.0
ACTION_FOLLOWUP_COOLDOWN = 5.0
TICK_TOLERANCE_SECONDS = 2.0
SOFTWARE_CONFLICT_DELAY = 1.2
MIN_12V_BUS_VOLTAGE = 7.5
MIN_SAFE_UPDATE_VOLTAGE = 12.0

_RFC1918_NETS = (
  ip_network("10.0.0.0/8"),
  ip_network("172.16.0.0/12"),
  ip_network("192.168.0.0/16"),
)
_TAILSCALE_CGNAT = ip_network("100.64.0.0/10")
_IPV6_ULA = ip_network("fc00::/7")
_LOCAL_SUFFIXES = (".local", ".lan", ".home", ".home.arpa", ".internal")
_VALID_LOCAL_HOST_RE = re.compile(r"^[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_NUMERIC_LABEL_RE = re.compile(r"^(?:[0-9]+|0x[0-9a-f]+)$", re.I)


def _is_private_or_local_host(hostname: str) -> bool:
  host = hostname.strip().rstrip(".").lower()
  if not host:
    return False
  # Reject dotless numeric/hex/octal IPv4 aliases (e.g. http://134744072/ -> 8.8.8.8)
  if _NUMERIC_LABEL_RE.fullmatch(host):
    return False
  try:
    addr = ip_address(host)
  except ValueError:
    if not _VALID_LOCAL_HOST_RE.fullmatch(host):
      return False
    # Reject all-numeric dot labels (e.g. octal IPv4 aliases)
    if all(_NUMERIC_LABEL_RE.fullmatch(lbl) for lbl in host.split(".")):
      return False
    return "." not in host or host.endswith(_LOCAL_SUFFIXES)
  if isinstance(addr, IPv4Address):
    return (
      addr.is_loopback
      or addr in _TAILSCALE_CGNAT
      or any(addr in net for net in _RFC1918_NETS)
    )
  if isinstance(addr, IPv6Address):
    return addr.is_loopback or addr in _IPV6_ULA
  return False


def _valid_webhook_url(raw: str | None) -> tuple[str | None, str | None]:
  """Validate webhook URL; require HTTPS for public hosts and allow HTTP only on LAN/Tailscale."""
  if not isinstance(raw, str):
    return None, None
  url = raw.strip()
  if not url:
    return None, None
  if len(url) > 1024 or any(ord(ch) < 33 or ord(ch) > 126 for ch in url):
    return None, "Invalid Webhook URL"
  try:
    parsed = urlsplit(url)
    port = parsed.port
  except ValueError:
    return None, "Invalid Webhook URL"
  if parsed.scheme not in ("http", "https") or not parsed.hostname:
    return None, "Invalid Webhook URL"
  if parsed.username or parsed.password:
    return None, "Remove credentials from URL"
  if port is not None and not (1 <= port <= 65535):
    return None, "Invalid Webhook URL port"
  if parsed.scheme == "http" and not _is_private_or_local_host(parsed.hostname):
    return None, "Use HTTPS for public HA URL"
  return url, None


def _is_quota_error(exc: BaseException) -> bool:
  seen: set[int] = set()
  cur: BaseException | None = exc
  while cur is not None and id(cur) not in seen:
    seen.add(id(cur))
    if isinstance(cur, OSError) and getattr(cur, "errno", None) == errno.EDQUOT:
      return True
    cur = cur.__cause__ or cur.__context__
  return False


def _sanitize_number(value: Any) -> float | int | None:
  if isinstance(value, bool) or not isinstance(value, (int, float)):
    return None
  try:
    fval = float(value)
  except OverflowError:
    return None
  return value if math.isfinite(fval) else None


def _sanitize_json(value: Any, *, depth: int = 0) -> Any:
  """Recursively replace non-finite floats so json.dumps(allow_nan=False) never crashes."""
  if depth > 12:
    return None
  if isinstance(value, bool) or value is None or isinstance(value, (int, str)):
    return value
  if isinstance(value, float):
    return value if math.isfinite(value) else None
  if isinstance(value, dict):
    return {
      str(k): _sanitize_json(v, depth=depth + 1)
      for k, v in value.items()
      if isinstance(k, str)
    }
  if isinstance(value, (list, tuple)):
    return [_sanitize_json(v, depth=depth + 1) for v in value]
  return None


def _format_age(seconds: float) -> str:
  secs = max(0, int(seconds))
  if secs < 60:
    return f"{secs}s ago"
  mins = secs // 60
  if mins < 60:
    return f"{mins}m ago"
  return f"{mins // 60}h ago"


def _project_navigation(nav: dict[str, Any], *, include_location: bool) -> dict[str, Any]:
  """Filter navigation_status to honor sendLocation=False without leaking coordinates."""
  if include_location:
    out: dict[str, Any] = {}
    for key in (
      "status",
      "enabled",
      "activeRouteSource",
      "turnSlowdownPercent",
      "instruction",
      "revision",
      "destination",
      "location",
      "distanceRemaining",
      "etaSeconds",
    ):
      if key in nav:
        out[key] = nav[key]
    return out
  out = {}
  if isinstance(nav.get("status"), str):
    out["status"] = nav["status"]
  if isinstance(nav.get("enabled"), bool):
    out["enabled"] = nav["enabled"]
  return out


def _safe_event_ms(ev: dict[str, Any]) -> int:
  val = _sanitize_number(ev.get("systemTimeMs"))
  return int(val) if val is not None and val > 0 else 0


def _project_sentry_events(events_obj: dict[str, Any]) -> dict[str, Any]:
  """Preserve exact upstream fields & pre-truncation counts expected by HA Sentry sensors/image."""
  events = events_obj.get("events")
  if not isinstance(events, list):
    return dict(events_obj)
  valid = [e for e in events if isinstance(e, dict)]
  newest = sorted(valid, key=_safe_event_ms, reverse=True)[:12]
  compact = []
  for item in newest:
    entry: dict[str, Any] = {}
    for k in ("eventId", "kind", "systemTimeMs", "simulated", "images"):
      if k in item:
        entry[k] = item[k]
    compact.append(entry)
  out: dict[str, Any] = {
    "events": compact,
    "totalCount": len(valid),
    "warningCount": sum(1 for e in valid if e.get("kind") == "warning"),
    "alarmCount": sum(1 for e in valid if e.get("kind") == "alarm"),
    "batteryCount": sum(1 for e in valid if e.get("kind") == "battery"),
  }
  for k in ("storageBytes", "capacity"):
    if k in events_obj:
      out[k] = events_obj[k]
  return out


def _project_crash_reports(crash_obj: dict[str, Any]) -> dict[str, Any]:
  """Preserve exact upstream fields expected by HA crash_report_count sensor."""
  reports = crash_obj.get("reports")
  valid_reports = [r for r in reports if isinstance(r, dict)] if isinstance(reports, list) else []
  count = _sanitize_number(crash_obj.get("reportCount"))
  out: dict[str, Any] = {
    "reportCount": int(count) if count is not None else len(valid_reports),
    "reports": [
      {k: r[k] for k in ("name", "id", "timestamp") if k in r}
      for r in valid_reports[:10]
    ],
  }
  if "storageBytes" in crash_obj:
    out["storageBytes"] = crash_obj["storageBytes"]
  return out


def _project_system_summary(summary: dict[str, Any]) -> dict[str, Any]:
  return {
    k: summary[k]
    for k in (
      "deviceType",
      "cpuPercent",
      "memory",
      "batteryVoltage",
      "storage",
      "recordingStorage",
      "uptimeSeconds",
      "vitals",
    )
    if k in summary
  }


def _project_drive_stats(stats: dict[str, Any]) -> dict[str, Any]:
  out: dict[str, Any] = {}
  for k in ("analysis", "totals", "week", "lastDrive", "records", "coverage"):
    if k in stats:
      out[k] = stats[k]
  if isinstance(stats.get("models"), list):
    out["models"] = stats["models"][:16]
  return out


class _PersistentHttpPool:
  """Keep-alive HTTP/HTTPS connection with idle TTL, safe GET-only retry, and length validation."""

  def __init__(self, *, timeout: float, max_idle: float) -> None:
    self._timeout = timeout
    self._max_idle = max_idle
    self._key: tuple[str, str, int] | None = None
    self._conn: http.client.HTTPConnection | None = None
    self._last_used: float = 0.0
    self._ssl_ctx: ssl.SSLContext | None = None

  def close(self) -> None:
    if self._conn is not None:
      try:
        self._conn.close()
      except Exception:
        pass
      self._conn = None
      self._key = None
      self._last_used = 0.0

  def _get_conn(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
    now = time.monotonic()
    key = (scheme, host, port)
    if (
      self._conn is not None
      and self._key == key
      and (now - self._last_used) < self._max_idle
    ):
      return self._conn
    self.close()
    if scheme == "https":
      if self._ssl_ctx is None:
        self._ssl_ctx = ssl.create_default_context()
      self._conn = http.client.HTTPSConnection(
        host, port, timeout=self._timeout, context=self._ssl_ctx
      )
    else:
      self._conn = http.client.HTTPConnection(host, port, timeout=self._timeout)
    self._key = key
    return self._conn

  def request(
    self,
    scheme: str,
    host: str,
    port: int,
    method: str,
    path: str,
    *,
    headers: dict[str, str],
    body: bytes | None = None,
    max_bytes: int = MAX_RESPONSE_BYTES,
  ) -> tuple[int, Any, bytes]:
    req_headers = {"Connection": "keep-alive", **headers}
    if body is not None:
      req_headers["Content-Length"] = str(len(body))

    # Never blindly auto-replay non-idempotent POSTs on broken sockets.
    max_attempts = 2 if method == "GET" else 1
    for attempt in range(max_attempts):
      conn = self._get_conn(scheme, host, port)
      try:
        conn.request(method, path, body=body, headers=req_headers)
        resp = conn.getresponse()
        raw = resp.read(max_bytes + 1)
        status = resp.status
        resp_headers = resp.headers
        if len(raw) > max_bytes:
          self.close()
          raise ValueError("Response exceeds size cap")
        declared_len = resp_headers.get("Content-Length") if resp_headers else None
        if declared_len is not None and declared_len.isdigit() and len(raw) != int(declared_len):
          self.close()
          raise http.client.IncompleteRead(raw, int(declared_len) - len(raw))
        if resp.will_close:
          self.close()
        else:
          self._last_used = time.monotonic()
        return status, resp_headers, raw
      except (
        http.client.RemoteDisconnected,
        http.client.BadStatusLine,
        BrokenPipeError,
        ConnectionResetError,
        ConnectionAbortedError,
        ssl.SSLEOFError,
      ):
        self.close()
        if attempt + 1 < max_attempts:
          continue
        raise
      except Exception:
        self.close()
        raise


class _LocalGalaxyClient:
  """Keep-alive loopback client matching StarPilot's real Galaxy HTTP API."""

  def __init__(self, host: str = LOCAL_GALAXY_HOST, port: int = LOCAL_GALAXY_PORT) -> None:
    self._host = host
    self._port = port
    self._origin = f"http://{host}:{port}"
    self._pool = _PersistentHttpPool(timeout=LOCAL_TIMEOUT, max_idle=GALAXY_IDLE_TTL)
    self._cookies: dict[str, str] = {}
    self._last_auth_fail: float | None = None
    self.auth_error: bool = False

  def close(self) -> None:
    self._pool.close()

  def _store_cookies(self, headers: Any) -> None:
    raw_list = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else []
    for raw in raw_list or ():
      try:
        cookie = SimpleCookie()
        cookie.load(raw)
      except Exception:
        continue
      for k, morsel in cookie.items():
        if k == "galaxy_session" and morsel.value:
          self._cookies[k] = morsel.value

  def _cookie_header(self) -> str | None:
    if not self._cookies:
      return None
    return "; ".join(f"{k}={v}" for k, v in self._cookies.items())

  def _bootstrap_session(self, password: str | None) -> bool:
    """Authenticate against real StarPilot Galaxy: GET /api/auth/session, then POST /api/auth/login."""
    now = time.monotonic()
    if self._last_auth_fail is not None and (now - self._last_auth_fail) < 60.0:
      return False

    headers = {
      "Accept": "application/json",
      "User-Agent": f"StarPilot-ZeroG-HA/{MODULE_VERSION}",
    }
    try:
      status, resp_headers, raw = self._pool.request(
        "http", self._host, self._port, "GET", "/api/auth/session", headers=headers
      )
      self._store_cookies(resp_headers)
      if status == 200:
        parsed = json.loads(raw.decode("utf-8")) if raw else {}
        if isinstance(parsed, dict) and parsed.get("authenticated") is True:
          self.auth_error = False
          self._last_auth_fail = None
          return True
    except Exception as exc:
      if _is_quota_error(exc):
        raise
      self._last_auth_fail = now
      return False

    if not password:
      self.auth_error = True
      self._last_auth_fail = now
      return False

    self._cookies.clear()
    login_body = json.dumps({"password": password}, separators=(",", ":")).encode("utf-8")
    login_headers = {
      "Content-Type": "application/json",
      "Accept": "application/json",
      "Origin": self._origin,
      "Referer": self._origin + "/",
      "User-Agent": f"StarPilot-ZeroG-HA/{MODULE_VERSION}",
    }
    try:
      status, resp_headers, _ = self._pool.request(
        "http",
        self._host,
        self._port,
        "POST",
        "/api/auth/login",
        headers=login_headers,
        body=login_body,
      )
      self._store_cookies(resp_headers)
      if status == 200 and self._cookies.get("galaxy_session"):
        self.auth_error = False
        self._last_auth_fail = None
        return True
    except Exception as exc:
      if _is_quota_error(exc):
        raise
    self.auth_error = True
    self._last_auth_fail = now
    return False

  def _request_json(
    self,
    method: str,
    path: str,
    body: dict[str, Any] | None = None,
    password: str | None = None,
    *,
    allow_reauth: bool = True,
  ) -> tuple[int, dict[str, Any] | None]:
    headers: dict[str, str] = {
      "Accept": "application/json",
      "User-Agent": f"StarPilot-ZeroG-HA/{MODULE_VERSION}",
    }
    cookie = self._cookie_header()
    if cookie:
      headers["Cookie"] = cookie
    raw_body: bytes | None = None
    if method == "POST":
      headers["Origin"] = self._origin
      headers["Referer"] = self._origin + "/"
    if body is not None:
      raw_body = json.dumps(body, separators=(",", ":")).encode("utf-8")
      headers["Content-Type"] = "application/json"

    try:
      status, resp_headers, raw = self._pool.request(
        "http", self._host, self._port, method, path, headers=headers, body=raw_body
      )
    except Exception as exc:
      if _is_quota_error(exc):
        raise
      return 0, None

    self._store_cookies(resp_headers)
    if status == 401 and allow_reauth:
      if self._bootstrap_session(password):
        return self._request_json(method, path, body, password, allow_reauth=False)
      return 401, None

    if status == 401:
      self.auth_error = True
      return 401, None

    if not raw:
      return status, None
    try:
      parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
      return status, None
    return status, parsed if isinstance(parsed, dict) else None

  def _get_json(self, path: str, password: str | None) -> dict[str, Any] | None:
    status, data = self._request_json("GET", path, password=password)
    return data if status == 200 else None

  def collect_snapshot(
    self,
    password: str | None,
    *,
    include_heavy: bool,
    include_location: bool,
    include_parked_sentry: bool = False,
    timezone_name: str = "UTC",
  ) -> dict[str, Any]:
    if not self._cookies and not self._bootstrap_session(password):
      if self.auth_error:
        return {}

    out: dict[str, Any] = {}
    state = self._get_json("/api/device/state", password)
    if state is not None:
      out["device_state"] = state
    summary = self._get_json("/api/system/summary", password)
    if summary is not None:
      out["system_summary"] = _project_system_summary(summary)

    if include_parked_sentry and not include_heavy and not self.auth_error:
      sentry_ev = self._get_json("/api/sentry/events", password)
      if sentry_ev is not None:
        out["sentry_events"] = _project_sentry_events(sentry_ev)
      sentry_notif = self._get_json("/api/sentry/notifications", password)
      if sentry_notif is not None:
        out["sentry_notifications"] = sentry_notif
      return out

    nav = self._get_json("/api/navigation/status", password)
    if nav is not None:
      out["navigation_status"] = _project_navigation(nav, include_location=include_location)

    if include_heavy and not self.auth_error:
      name_obj = self._get_json("/api/galaxy/device-name", password)
      if isinstance(name_obj, dict):
        name = name_obj.get("name")
        if isinstance(name, str) and name.strip():
          out["device_name"] = name.strip()[:96]
      tz_q = quote(timezone_name or "UTC", safe="")
      stats = self._get_json(f"/api/drives/stats?timezone={tz_q}", password)
      if stats is not None:
        out["drive_stats"] = _project_drive_stats(stats)
      for key, path in (
        ("software_status", "/api/software/status"),
        ("model_status", "/api/models/status"),
        ("map_status", "/api/maps/status"),
        ("map_operation", "/api/maps/operation"),
        ("sentry_notifications", "/api/sentry/notifications"),
        ("galaxy_status", "/api/galaxy/status"),
      ):
        res = self._get_json(path, password)
        if res is not None:
          out[key] = res
      sentry_ev = self._get_json("/api/sentry/events", password)
      if sentry_ev is not None:
        out["sentry_events"] = _project_sentry_events(sentry_ev)
      crashes = self._get_json("/api/crash-reports", password)
      if crashes is not None:
        out["crash_reports"] = _project_crash_reports(crashes)

    return out

  def _nav_action_with_revision(self, body: dict[str, Any], password: str | None) -> bool:
    for _ in range(2):
      nav = self._get_json("/api/navigation/status", password)
      rev = nav.get("revision") if isinstance(nav, dict) else None
      payload = dict(body)
      if rev is not None:
        payload["revision"] = rev
      status, _ = self._request_json("POST", "/api/navigation/action", payload, password=password)
      if status == 200:
        return True
      if status != 409:
        return False
    return False

  @staticmethod
  def _is_updater_readiness_conflict(resp_data: dict[str, Any] | None) -> bool:
    if not isinstance(resp_data, dict):
      return True
    err = str(resp_data.get("error") or resp_data.get("detail") or "").lower()
    if not err:
      return True
    return any(
      phrase in err
      for phrase in ("not ready", "initializing", "warming", "wait", "status", "starting", "refresh")
    )

  def _verify_parked_and_12v(self, password: str | None) -> tuple[bool, str | None]:
    state = self._get_json("/api/device/state", password)
    if not isinstance(state, dict) or state.get("state") != "parked":
      return False, "vehicle_not_parked"
    summary = self._get_json("/api/system/summary", password)
    voltage = summary.get("batteryVoltage") if isinstance(summary, dict) else None
    v_num = _sanitize_number(voltage)
    if v_num is None:
      return False, "voltage_unknown"
    if float(v_num) > MIN_12V_BUS_VOLTAGE and float(v_num) < MIN_SAFE_UPDATE_VOLTAGE:
      return False, "low_12v_battery"
    return True, None

  def _software_action_with_warmup(
    self,
    action: str,
    password: str | None,
    *,
    require_parked_12v: bool,
    sleep_fn: Any = time.sleep,
  ) -> tuple[bool, str | None]:
    for attempt in range(3):
      if require_parked_12v:
        ok_safe, err_safe = self._verify_parked_and_12v(password)
        if not ok_safe:
          return False, err_safe

      sw = self._get_json("/api/software/status", password)
      if not isinstance(sw, dict):
        return False, "software_status_unavailable"
      body: dict[str, Any] = {"action": action}
      if action in ("update", "install"):
        updater = sw.get("updater") if isinstance(sw.get("updater"), dict) else {}
        installed = sw.get("installed") if isinstance(sw.get("installed"), dict) else {}
        branch = updater.get("targetBranch") or installed.get("branch")
        if not isinstance(branch, str) or not branch.strip():
          return False, "unknown_target_branch"
        body["branch"] = branch.strip()[:80]

      status, resp_data = self._request_json("POST", "/api/software/action", body, password=password)
      if status == 200:
        return True, None
      if status == 409 and attempt < 2 and self._is_updater_readiness_conflict(resp_data):
        sleep_fn(SOFTWARE_CONFLICT_DELAY)
        continue
      return False, f"http_{status}"
    return False, "conflict"

  def execute_safe_command(
    self,
    cmd: dict[str, Any],
    password: str | None,
    *,
    driving: bool | None,
    allow_software_updates: bool,
  ) -> tuple[bool, str | None]:
    if not self._cookies and not self._bootstrap_session(password):
      return False, "galaxy_auth_required"

    action = cmd.get("action")
    if action == "send_destination":
      lat = _sanitize_number(cmd.get("latitude"))
      lon = _sanitize_number(cmd.get("longitude"))
      if lat is None or lon is None or not (-90.0 <= float(lat) <= 90.0 and -180.0 <= float(lon) <= 180.0):
        return False, "invalid_coordinates"
      dest: dict[str, Any] = {
        "name": str(cmd.get("name") or "Destination").strip()[:120] or "Destination",
        "latitude": float(lat),
        "longitude": float(lon),
      }
      if isinstance(cmd.get("address"), str) and cmd["address"].strip():
        dest["address"] = cmd["address"].strip()[:200]
      ok = self._nav_action_with_revision({"action": "select", "destination": dest}, password)
      return (True, None) if ok else (False, "nav_select_failed")

    if action == "clear_destination":
      ok = self._nav_action_with_revision({"action": "clear"}, password)
      return (True, None) if ok else (False, "nav_clear_failed")

    if action == "check_updates":
      return self._software_action_with_warmup("check", password, require_parked_12v=False)

    if action in ("update", "install", "download_update", "install_update", "check_and_update"):
      if not allow_software_updates:
        return False, "software_updates_disabled"
      if driving is not False:
        return False, "vehicle_not_parked"
      sw_action = "install" if action in ("install", "install_update") else "update"
      return self._software_action_with_warmup(sw_action, password, require_parked_12v=True)

    if action == "set_sentry_alert":
      alert = cmd.get("alert")
      enabled = cmd.get("enabled")
      if alert not in ("motion", "battery") or not isinstance(enabled, bool):
        return False, "invalid_sentry_alert"
      status, _ = self._request_json(
        "POST",
        "/api/sentry/notifications",
        {"action": "setAlert", "alert": alert, "enabled": enabled},
        password=password,
      )
      return (True, None) if status == 200 else (False, f"http_{status}")

    return False, "unsupported_action"


def _fit_payload_to_budget(payload: dict[str, Any]) -> bytes:
  """Encode payload cleanly with a hard <= MAX_OUTBOUND_BYTES guarantee."""
  sanitized = _sanitize_json(payload)
  body = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
  if len(body) <= MAX_OUTBOUND_BYTES:
    return body
  galaxy = sanitized.get("galaxy")
  if isinstance(galaxy, dict):
    for drop_key in (
      "crash_reports",
      "sentry_events",
      "map_operation",
      "map_status",
      "model_status",
      "drive_stats",
      "software_status",
      "navigation_status",
    ):
      if drop_key in galaxy:
        galaxy.pop(drop_key, None)
        body = json.dumps(sanitized, separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(body) <= MAX_OUTBOUND_BYTES:
          return body
  # Hard final fallback: strip galaxy entirely so outbound body NEVER exceeds HA's cap.
  minimal = {
    k: sanitized[k]
    for k in (
      "schema_version",
      "source",
      "module_version",
      "event",
      "timestamp",
      "vehicle_state",
      "driving",
      "config",
      "accept_commands",
      "power",
      "location",
      "command_results",
    )
    if k in sanitized
  }
  return json.dumps(minimal, separators=(",", ":"), allow_nan=False).encode("utf-8")


class _HomeAssistantBridge:
  """Non-blocking background bridge keeping handle() well below ZeroG's 2s timeout."""

  def __init__(
    self,
    galaxy_host: str = LOCAL_GALAXY_HOST,
    galaxy_port: int = LOCAL_GALAXY_PORT,
  ) -> None:
    self._lock = threading.Lock()
    self._wake = threading.Event()
    self._stop_event = threading.Event()
    self._thread: threading.Thread | None = None
    self._galaxy = _LocalGalaxyClient(galaxy_host, galaxy_port)
    self._webhook_pool = _PersistentHttpPool(timeout=HTTP_TIMEOUT, max_idle=WEBHOOK_IDLE_TTL)

    self._webhook_url: str | None = None
    self._webhook_url_error: str | None = None
    self._galaxy_password: str | None = None
    self._last_secret_read: float | None = None
    self._push_interval: int = 30
    self._parked_interval: int = 900
    self._send_location: bool = True
    self._send_galaxy_stats: bool = True
    self._allow_remote_actions: bool = True
    self._allow_software_updates: bool = False
    self._ha_timezone: str = "UTC"

    self._driving: bool | None = None
    self._power: dict[str, Any] = {}
    self._location: dict[str, Any] = {}
    self._navigation: dict[str, Any] = {}

    self._pending_event: str | None = None
    self._force_heavy: bool = True
    self._pending_results: list[dict[str, Any]] = []
    self._last_push_mono: float | None = None
    self._last_galaxy_sync_mono: float | None = None
    self._last_action_followup_mono: float | None = None
    self._backoff_until: float = 0.0
    self._consecutive_errors: int = 0
    self._post_drive_retries_left: int = 0
    self._ready_confirm_pending: bool = False
    self._last_route_id: str | None = None
    self._next_post_drive_mono: float = 0.0

    self._last_success_mono: float | None = None
    self._status_text: str = "Not configured"

  def stop(self) -> None:
    self._stop_event.set()
    self._wake.set()
    if self._thread is not None and self._thread.is_alive():
      self._thread.join(timeout=2.0)
    self._galaxy.close()
    self._webhook_pool.close()

  def _ensure_thread(self) -> None:
    if self._thread is None or not self._thread.is_alive():
      self._stop_event.clear()
      self._thread = threading.Thread(target=self._run_loop, name="zerog-ha-bridge", daemon=True)
      self._thread.start()

  def _refresh_secrets_if_due(self, context: Any, event: str, now: float) -> None:
    if (
      self._last_secret_read is not None
      and event not in ("startup", "action")
      and (now - self._last_secret_read) < SECRET_CACHE_TTL
    ):
      return
    secret_fn = getattr(context, "secret", None)
    if not callable(secret_fn):
      return
    try:
      raw_url = secret_fn("webhookUrl")
      raw_pwd = secret_fn("galaxyPassword")
    except Exception:
      return
    self._last_secret_read = now
    url, err = _valid_webhook_url(raw_url)
    self._webhook_url = url
    self._webhook_url_error = err
    self._galaxy_password = raw_pwd if isinstance(raw_pwd, str) and raw_pwd else None

  def ingest(self, event: str, data: dict[str, Any], context: Any) -> dict[str, str]:
    """Fast, strictly non-blocking ZeroG event handler (<5ms)."""
    settings = getattr(context, "settings", {}) or {}
    now = time.monotonic()
    should_wake = False

    with self._lock:
      self._refresh_secrets_if_due(context, event, now)
      self._push_interval = max(15, min(300, int(settings.get("pushInterval", 30))))
      self._parked_interval = max(60, min(1800, int(settings.get("parkedInterval", 900))))
      self._send_location = bool(settings.get("sendLocation", True))
      self._send_galaxy_stats = bool(settings.get("sendGalaxyStats", True))
      self._allow_remote_actions = bool(settings.get("allowRemoteActions", True))
      self._allow_software_updates = bool(settings.get("allowSoftwareUpdates", False))

      if event == "startup":
        self._pending_event = "startup"
        self._force_heavy = True
        should_wake = True
      elif event == "onroad":
        self._driving = True
        self._post_drive_retries_left = 0
        self._ready_confirm_pending = False
        self._pending_event = "onroad"
        self._force_heavy = True
        should_wake = True
      elif event == "offroad":
        was_driving = self._driving is True
        self._driving = False
        self._pending_event = "offroad"
        self._force_heavy = True
        self._post_drive_retries_left = MAX_POST_DRIVE_RETRIES
        self._ready_confirm_pending = was_driving
        self._next_post_drive_mono = now + POST_DRIVE_RETRY_DELAY
        should_wake = True
      elif event == "power" and isinstance(data, dict):
        self._power = dict(data)
        if isinstance(data.get("started"), bool):
          prev = self._driving
          self._driving = data["started"]
          if prev is None and self._pending_event is None and self._last_push_mono is not None:
            self._pending_event = "onroad" if self._driving else "offroad"
            should_wake = True
      elif event in ("location", "externalgps") and isinstance(data, dict):
        if data.get("hasFix"):
          self._location = dict(data)
      elif event == "navigation" and isinstance(data, dict):
        self._navigation = dict(data)
      elif event == "action" and isinstance(data, dict) and data.get("id") == "sync_now":
        self._pending_event = "sync_now"
        self._force_heavy = True
        self._backoff_until = 0.0
        should_wake = True
      elif event == "tick":
        interval = self._push_interval if self._driving is True else self._parked_interval
        if self._pending_event and now >= self._backoff_until:
          should_wake = True
        elif self._last_push_mono is None or (now - self._last_push_mono) >= max(
          1.0, interval - TICK_TOLERANCE_SECONDS
        ):
          self._pending_event = self._pending_event or "heartbeat"
          should_wake = True
        elif (
          self._driving is False
          and self._post_drive_retries_left > 0
          and now >= self._next_post_drive_mono
        ):
          self._pending_event = "post_drive_sync"
          self._force_heavy = True
          should_wake = True

      if not self._webhook_url:
        self._status_text = self._webhook_url_error or "Set Webhook URL in Settings"
        should_wake = False
      else:
        if self._last_success_mono is not None and self._consecutive_errors == 0 and now >= self._backoff_until:
          suffix = " (Galaxy auth needed)" if (self._send_galaxy_stats and self._galaxy.auth_error) else ""
          self._status_text = f"Connected · {_format_age(now - self._last_success_mono)}{suffix}"
        elif self._status_text in ("Not configured", "Connecting...") or self._status_text.startswith(("Set Webhook", "Invalid Webhook", "Use HTTPS")):
          self._status_text = "Connecting..."

      status = self._status_text[:128]

    if should_wake:
      self._ensure_thread()
      self._wake.set()

    return {"status": status}

  def _run_loop(self) -> None:
    while not self._stop_event.is_set():
      with self._lock:
        now = time.monotonic()
        wait_s = 30.0
        if self._pending_event and self._backoff_until > now:
          wait_s = min(30.0, max(0.5, self._backoff_until - now))
      self._wake.wait(timeout=wait_s)
      self._wake.clear()
      if self._stop_event.is_set():
        break
      try:
        self._flush_once()
      except Exception:
        self._record_error("Bridge error")

  def _flush_once(self) -> None:
    now = time.monotonic()
    with self._lock:
      url = self._webhook_url
      event_name = self._pending_event
      if not url or not event_name:
        return
      if now < self._backoff_until and event_name != "sync_now":
        return

      include_heavy = self._force_heavy
      password = self._galaxy_password
      send_location = self._send_location
      send_galaxy = self._send_galaxy_stats
      allow_actions = self._allow_remote_actions
      driving = self._driving
      tz_name = self._ha_timezone
      command_results = list(self._pending_results)
      self._pending_results.clear()

      # Prime 1 MiB/day budget: routine heartbeats send native ZeroG streams ONLY (zero loopback
      # connects!). Loopback Galaxy is queried on events + hourly parked 12V/Sentry check + 5m driving check.
      galaxy_age = (
        (now - self._last_galaxy_sync_mono) if self._last_galaxy_sync_mono is not None else None
      )
      hourly_parked_check = (
        send_galaxy
        and not include_heavy
        and driving is False
        and galaxy_age is not None
        and galaxy_age >= PARKED_GALAXY_REFRESH_SECONDS
      )
      periodic_driving_check = (
        send_galaxy
        and not include_heavy
        and driving is True
        and (galaxy_age is None or galaxy_age >= DRIVING_GALAXY_REFRESH_SECONDS)
      )
      query_galaxy = send_galaxy and (include_heavy or hourly_parked_check or periodic_driving_check)

      accept_commands = event_name != "action_followup" and allow_actions
      vehicle_state = (
        "driving" if driving is True else "parked" if driving is False else "unknown"
      )
      payload: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "source": "zerog",
        "module_version": MODULE_VERSION,
        "event": event_name,
        "timestamp": round(time.time(), 3),
        "vehicle_state": vehicle_state,
        "accept_commands": accept_commands,
        "config": {
          "push_interval": self._push_interval,
          "parked_interval": self._parked_interval,
          "allow_software_updates": self._allow_software_updates,
        },
      }
      if driving is not None:
        payload["driving"] = driving
      if self._power:
        payload["power"] = dict(self._power)
      if send_location and self._location:
        payload["location"] = dict(self._location)
      if send_location and self._navigation:
        payload["navigation"] = dict(self._navigation)
      if command_results:
        payload["command_results"] = command_results

      self._pending_event = None
      self._force_heavy = False

    # Event-driven / budget-capped local loopback Galaxy snapshot
    galaxy_data: dict[str, Any] = {}
    if query_galaxy:
      try:
        galaxy_data = self._galaxy.collect_snapshot(
          password,
          include_heavy=include_heavy,
          include_location=send_location,
          include_parked_sentry=hourly_parked_check,
          timezone_name=tz_name,
        )
      except OSError as err:
        if _is_quota_error(err):
          self._restore_failed_push(event_name, include_heavy, command_results)
          self._handle_quota_backoff()
          return
      if galaxy_data:
        payload["galaxy"] = galaxy_data

    # Push payload to Home Assistant webhook (requires explicit ok + protocol ack).
    reply_json = self._post_webhook(url, payload)
    if reply_json is None:
      self._restore_failed_push(event_name, include_heavy, command_results)
      return

    now_done = time.monotonic()
    with self._lock:
      # Stamp _last_push_mono at push start (now) so cadence doesn't drift by HTTP RTT.
      self._last_push_mono = now
      self._last_success_mono = now_done
      self._consecutive_errors = 0
      self._backoff_until = 0.0
      if query_galaxy and galaxy_data:
        self._last_galaxy_sync_mono = now_done
      elif include_heavy and send_galaxy and not galaxy_data:
        # Galaxy wasn't ready yet during startup — keep heavy pending for next check-in.
        self._force_heavy = True

      if isinstance(reply_json.get("timezone"), str) and reply_json["timezone"].strip():
        self._ha_timezone = reply_json["timezone"].strip()[:64]
      drive_stats = galaxy_data.get("drive_stats") if isinstance(galaxy_data, dict) else None
      analysis = drive_stats.get("analysis") if isinstance(drive_stats, dict) else None
      last_drive = drive_stats.get("lastDrive") if isinstance(drive_stats, dict) else None
      new_route_id = last_drive.get("routeId") if isinstance(last_drive, dict) and isinstance(last_drive.get("routeId"), str) else None
      if isinstance(analysis, dict) and analysis.get("state") in ("ready", "failed") and not analysis.get("running"):
        if self._ready_confirm_pending and new_route_id is not None and new_route_id == self._last_route_id:
          self._ready_confirm_pending = False
          self._post_drive_retries_left = max(1, self._post_drive_retries_left - 1)
          self._next_post_drive_mono = now_done + POST_DRIVE_RETRY_DELAY
        else:
          self._ready_confirm_pending = False
          self._post_drive_retries_left = 0
      elif driving is False and self._post_drive_retries_left > 0:
        self._post_drive_retries_left -= 1
        self._next_post_drive_mono = now_done + POST_DRIVE_RETRY_DELAY
      if new_route_id is not None:
        self._last_route_id = new_route_id

      suffix = " (Galaxy auth needed)" if (send_galaxy and self._galaxy.auth_error) else ""
      self._status_text = f"Connected · just now{suffix}"

    # Optional 2-way safe command execution (never recurse on action_followup!).
    commands = reply_json.get("commands")
    if accept_commands and isinstance(commands, list) and commands:
      results: list[dict[str, Any]] = []
      want_followup = False
      for cmd in commands[:MAX_COMMANDS_PER_REPLY]:
        if not isinstance(cmd, dict):
          continue
        cmd_id = cmd.get("id")
        if cmd.get("action") == "sync_now":
          results.append({"id": cmd_id, "ok": True})
          want_followup = True
          continue
        with self._lock:
          live_driving = self._driving
          live_allow = self._allow_remote_actions
          live_sw = self._allow_software_updates
          live_pwd = self._galaxy_password
        if not live_allow:
          results.append({"id": cmd_id, "ok": False, "error": "actions_disabled"})
          continue
        try:
          ok, err_code = self._galaxy.execute_safe_command(
            cmd, live_pwd, driving=live_driving, allow_software_updates=live_sw
          )
        except OSError as err:
          if _is_quota_error(err):
            if results:
              with self._lock:
                self._pending_results = (self._pending_results + results)[-16:]
            self._handle_quota_backoff()
            return
          ok, err_code = False, "io_error"
        res_entry: dict[str, Any] = {"id": cmd_id, "ok": ok}
        if err_code:
          res_entry["error"] = err_code
        results.append(res_entry)
        if ok:
          want_followup = True

      with self._lock:
        if results:
          self._pending_results = (self._pending_results + results)[-16:]
        if (want_followup or results) and (
          self._last_action_followup_mono is None
          or (now_done - self._last_action_followup_mono) >= ACTION_FOLLOWUP_COOLDOWN
        ):
          self._last_action_followup_mono = now_done
          self._pending_event = "action_followup"
          self._force_heavy = want_followup
          self._wake.set()

  def _restore_failed_push(
    self,
    event_name: str,
    include_heavy: bool,
    command_results: list[dict[str, Any]],
  ) -> None:
    """Preserve pending event, heavy flag, and command acks when a push fails or hits quota."""
    with self._lock:
      if self._pending_event is None:
        self._pending_event = event_name
      if include_heavy:
        self._force_heavy = True
      if command_results:
        self._pending_results = (command_results + self._pending_results)[:16]

  def _handle_quota_backoff(self) -> None:
    self._galaxy.close()
    self._webhook_pool.close()
    with self._lock:
      self._backoff_until = time.monotonic() + PRIME_BACKOFF_SECONDS
      self._status_text = "Prime daily limit · paused"

  def _post_webhook(self, url: str, payload: dict[str, Any]) -> dict[str, Any] | None:
    parsed = urlsplit(url)
    scheme = parsed.scheme
    host = parsed.hostname or ""
    port = parsed.port or (443 if scheme == "https" else 80)
    path = parsed.path or "/"
    if parsed.query:
      path = f"{path}?{parsed.query}"

    body = _fit_payload_to_budget(payload)
    headers = {
      "Content-Type": "application/json",
      "Accept": "application/json",
      "User-Agent": f"StarPilot-ZeroG-HA/{MODULE_VERSION}",
    }
    try:
      status, resp_headers, raw = self._webhook_pool.request(
        scheme, host, port, "POST", path, headers=headers, body=body, max_bytes=65536
      )
    except OSError as err:
      if _is_quota_error(err):
        self._handle_quota_backoff()
        return None
      self._record_error("HA unreachable")
      return None
    except (http.client.HTTPException, ValueError):
      self._record_error("HA HTTP error")
      return None

    if status == 429:
      retry_after = 60.0
      hdr = resp_headers.get("Retry-After") if resp_headers else None
      if hdr and hdr.isdigit():
        retry_after = max(30.0, min(1800.0, float(hdr)))
      with self._lock:
        self._backoff_until = time.monotonic() + retry_after
        self._consecutive_errors += 1
        self._status_text = f"Rate limited · retry {int(retry_after)}s"
      return None

    if status != 200:
      self._record_error(f"HA HTTP {status}")
      return None

    if not raw:
      self._record_error("Webhook not active in HA")
      return None
    try:
      parsed_reply = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
      self._record_error("Unexpected HA reply")
      return None
    if (
      not isinstance(parsed_reply, dict)
      or parsed_reply.get("ok") is not True
      or parsed_reply.get("protocol") != PROTOCOL_TAG
    ):
      self._record_error("Webhook not recognized")
      return None
    return parsed_reply

  def _record_error(self, label: str) -> None:
    with self._lock:
      self._consecutive_errors += 1
      delay = min(ERROR_BACKOFF_MAX, 15.0 * (2 ** min(self._consecutive_errors - 1, 4)))
      self._backoff_until = time.monotonic() + delay
      self._status_text = f"{label} · retry {int(delay)}s"


_BRIDGE = _HomeAssistantBridge()


def handle(event, data, context):
  """ZeroG managed service entrypoint."""
  return _BRIDGE.ingest(event, data if isinstance(data, dict) else {}, context)
