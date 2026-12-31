"""Redacted diagnostics support for StarPilot beta troubleshooting."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.core import HomeAssistant

from . import StarPilotConfigEntry
from .const import (
    CONF_CLOUDHOOK_URL,
    CONF_FALLBACK_FIRESTAR_URL,
    CONF_FIRESTAR_URL,
    CONF_PASSWORD,
    CONF_WEBHOOK_ID,
)

TO_REDACT: frozenset[str] = frozenset(
    {
        CONF_PASSWORD,
        CONF_FIRESTAR_URL,
        CONF_FALLBACK_FIRESTAR_URL,
        CONF_WEBHOOK_ID,
        CONF_CLOUDHOOK_URL,
        "url",
        "webhook_url",
        "slug",
        "latitude",
        "longitude",
        "address",
        "display_name",
        "cookies",
        "galaxy_session",
        "unique_id",
    }
)


def _redact(data: Any) -> Any:
    """Redact sensitive fields using HA's helper (with a safe fallback for standalone tests)."""
    try:
        from homeassistant.components.diagnostics import async_redact_data

        return async_redact_data(data, TO_REDACT)
    except ImportError:
        if isinstance(data, dict):
            return {
                k: "**REDACTED**" if k in TO_REDACT else _redact(v)
                for k, v in data.items()
            }
        if isinstance(data, list):
            return [_redact(item) for item in data]
        return data


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: StarPilotConfigEntry
) -> dict[str, Any]:
    """Return redacted diagnostics for a StarPilot config entry."""
    coordinator = entry.runtime_data
    data_dump: dict[str, Any] = {}
    if coordinator is not None and coordinator.data is not None:
        raw = asdict(coordinator.data)
        if raw.get("last_seen") is not None:
            raw["last_seen"] = raw["last_seen"].isoformat()
        data_dump = raw

    endpoints = [
        {"mode": ep.mode, "label": ep.redacted_label}
        for ep in getattr(getattr(coordinator, "client", None), "endpoints", ())
    ]
    return {
        "entry": {
            "entry_id": entry.entry_id,
            "title": entry.title,
            "data": _redact(dict(entry.data)),
            "options": dict(entry.options),
        },
        "endpoints": endpoints,
        "coordinator": {
            "active_endpoint": getattr(
                getattr(getattr(coordinator, "client", None), "active_endpoint", None),
                "mode",
                None,
            ),
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator is not None and coordinator.update_interval is not None
                else None
            ),
            "voltage_is_fresh": getattr(coordinator, "voltage_is_fresh", None),
        },
        "data": _redact(data_dump),
    }
