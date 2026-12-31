"""Home Assistant webhook & Nabu Casa cloudhook receiver for StarPilot ZeroG push telemetry."""

from __future__ import annotations

import json
import logging
import math
from typing import Any

from aiohttp import web

from homeassistant.core import HomeAssistant

from .const import DOMAIN, MAX_WEBHOOK_BYTES, ZEROG_PROTOCOL_TAG

_LOGGER = logging.getLogger(__name__)
_WEBHOOK_REGISTRY_KEY = f"{DOMAIN}_webhooks"


def _reject_non_finite(value: str) -> Any:
    """Reject NaN/Infinity/-Infinity JSON constants cleanly."""
    raise ValueError(f"Non-finite JSON constant: {value}")


def _has_non_finite(value: Any, *, depth: int = 0) -> bool:
    """Detect overflowed JSON floats such as 1e309 -> inf before mutating state."""
    if depth > 16:
        return False
    if isinstance(value, float):
        return not math.isfinite(value)
    if isinstance(value, dict):
        return any(_has_non_finite(v, depth=depth + 1) for v in value.values())
    if isinstance(value, list):
        return any(_has_non_finite(v, depth=depth + 1) for v in value)
    return False


async def async_generate_or_create_webhook_url(
    hass: HomeAssistant,
    webhook_id: str,
    *,
    existing_cloudhook_url: str | None = None,
) -> tuple[str, str | None, bool]:
    """Return (webhook_url, cloudhook_url_or_None, created_new_cloudhook)."""
    # Prefer Nabu Casa / Home Assistant Cloud cloudhook when available and logged in.
    try:
        from homeassistant.components import cloud

        if cloud.async_is_logged_in(hass):
            get_or_create = getattr(cloud, "async_get_or_create_cloudhook", None)
            if callable(get_or_create):
                cloud_url = await get_or_create(hass, webhook_id)
                if isinstance(cloud_url, str) and cloud_url.startswith("https://"):
                    return cloud_url, cloud_url, cloud_url != existing_cloudhook_url
            if isinstance(existing_cloudhook_url, str) and existing_cloudhook_url.startswith("https://"):
                return existing_cloudhook_url, existing_cloudhook_url, False
            cloud_url = await cloud.async_create_cloudhook(hass, webhook_id)
            if isinstance(cloud_url, str) and cloud_url.startswith("https://"):
                return cloud_url, cloud_url, True
    except Exception:  # noqa: BLE001
        pass

    if isinstance(existing_cloudhook_url, str) and existing_cloudhook_url.startswith("https://"):
        return existing_cloudhook_url, existing_cloudhook_url, False

    return generate_webhook_url(hass, webhook_id), None, False


async def async_delete_cloudhook(hass: HomeAssistant, webhook_id: str | None) -> None:
    """Delete an associated Nabu Casa cloudhook if one was created."""
    if not webhook_id:
        return
    try:
        from homeassistant.components import cloud

        if cloud.async_is_logged_in(hass):
            await cloud.async_delete_cloudhook(hass, webhook_id)
    except Exception:  # noqa: BLE001
        pass


def generate_webhook_url(hass: HomeAssistant, webhook_id: str) -> str:
    """Return the direct webhook URL for ZeroG setup, with a clear fallback if URL is unset."""
    try:
        from homeassistant.components import webhook as ha_webhook

        url = ha_webhook.async_generate_url(hass, webhook_id, allow_ip=True)
        if isinstance(url, str) and url.startswith(("http://", "https://")):
            return url
    except TypeError:
        try:
            from homeassistant.components import webhook as ha_webhook

            url = ha_webhook.async_generate_url(hass, webhook_id)
            if isinstance(url, str) and url.startswith(("http://", "https://")):
                return url
        except Exception:  # noqa: BLE001
            pass
    except Exception:  # noqa: BLE001
        pass

    base = (
        getattr(getattr(hass, "config", None), "external_url", None)
        or getattr(getattr(hass, "config", None), "internal_url", None)
        or "https://YOUR-HOME-ASSISTANT-URL"
    )
    return f"{str(base).rstrip('/')}/api/webhook/{webhook_id}"


async def _read_bounded_body(request: Any) -> tuple[bytes | None, int | None]:
    """Read request body safely from either aiohttp.web.Request or HA Cloud MockRequest."""
    content_length = getattr(request, "content_length", None)
    if isinstance(content_length, int) and content_length > MAX_WEBHOOK_BYTES:
        return None, 413

    content = getattr(request, "content", None)
    iter_chunked = getattr(content, "iter_chunked", None) if content is not None else None
    if callable(iter_chunked):
        chunks = bytearray()
        try:
            async for chunk in iter_chunked(16384):
                chunks.extend(chunk)
                if len(chunks) > MAX_WEBHOOK_BYTES:
                    return None, 413
        except Exception:  # noqa: BLE001
            return None, 400
        return bytes(chunks), None

    # HA Cloud cloudhook forwarding passes a MockRequest supporting read() / text().
    read_fn = getattr(request, "read", None)
    if callable(read_fn):
        try:
            raw = await read_fn()
        except Exception:  # noqa: BLE001
            return None, 400
        if isinstance(raw, str):
            raw = raw.encode("utf-8")
        if not isinstance(raw, (bytes, bytearray)):
            return None, 400
        if len(raw) > MAX_WEBHOOK_BYTES:
            return None, 413
        return bytes(raw), None

    text_fn = getattr(request, "text", None)
    if callable(text_fn):
        try:
            text = await text_fn()
        except Exception:  # noqa: BLE001
            return None, 400
        raw_bytes = text.encode("utf-8") if isinstance(text, str) else b""
        if len(raw_bytes) > MAX_WEBHOOK_BYTES:
            return None, 413
        return raw_bytes, None

    return None, 400


async def _handle_zerog_webhook(
    hass: HomeAssistant,
    webhook_id: str,
    request: web.Request,
) -> web.Response:
    """Handle an incoming POST push from StarPilot's ZeroG Home Assistant Bridge."""
    entry_id = hass.data.get(_WEBHOOK_REGISTRY_KEY, {}).get(webhook_id)
    coordinator = hass.data.get(DOMAIN, {}).get(entry_id) if entry_id else None
    if coordinator is None or not getattr(coordinator, "is_zerog_mode", False):
        return web.json_response({"ok": False, "error": "unknown_webhook"}, status=404)

    raw_bytes, err_status = await _read_bounded_body(request)
    if err_status is not None:
        err_name = "payload_too_large" if err_status == 413 else "read_error"
        return web.json_response({"ok": False, "error": err_name}, status=err_status)

    if not raw_bytes:
        return web.json_response({"ok": False, "error": "empty_body"}, status=400)

    try:
        payload = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_non_finite)
    except (UnicodeDecodeError, ValueError):
        return web.json_response({"ok": False, "error": "invalid_json"}, status=400)

    if (
        not isinstance(payload, dict)
        or type(payload.get("schema_version")) is not int
        or payload.get("schema_version") != 1
        or payload.get("source") != "zerog"
        or _has_non_finite(payload)
    ):
        return web.json_response({"ok": False, "error": "invalid_payload"}, status=400)

    try:
        commands = coordinator.async_handle_zerog_push(payload)
    except ValueError as err:
        return web.json_response({"ok": False, "error": str(err)}, status=400)

    ha_tz = str(getattr(getattr(hass, "config", None), "time_zone", None) or "UTC")
    response_body: dict[str, Any] = {
        "ok": True,
        "protocol": ZEROG_PROTOCOL_TAG,
        "timezone": ha_tz,
    }
    if commands:
        response_body["commands"] = commands
    return web.json_response(response_body, status=200)


def async_register_zerog_webhook(
    hass: HomeAssistant,
    entry_id: str,
    webhook_id: str,
    device_name: str,
) -> None:
    """Register a StarPilot ZeroG push webhook with Home Assistant."""
    registry = hass.data.setdefault(_WEBHOOK_REGISTRY_KEY, {})
    registry[webhook_id] = entry_id
    try:
        from homeassistant.components import webhook as ha_webhook

        ha_webhook.async_register(
            hass,
            DOMAIN,
            f"StarPilot ZeroG ({device_name})",
            webhook_id,
            _handle_zerog_webhook,
            allowed_methods=["POST"],
        )
    except ImportError:
        _LOGGER.debug("HA webhook component unavailable; registered in-memory only")


def async_unregister_zerog_webhook(hass: HomeAssistant, webhook_id: str | None) -> None:
    """Unregister a StarPilot ZeroG push webhook cleanly."""
    if not webhook_id:
        return
    registry = hass.data.get(_WEBHOOK_REGISTRY_KEY)
    if isinstance(registry, dict):
        registry.pop(webhook_id, None)
    try:
        from homeassistant.components import webhook as ha_webhook

        ha_webhook.async_unregister(hass, webhook_id)
    except (ImportError, KeyError, ValueError):
        pass
