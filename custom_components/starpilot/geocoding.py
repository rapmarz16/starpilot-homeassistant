"""Lightweight destination resolution (HA zones, coordinates, and OpenStreetMap Nominatim)."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import re
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

NOMINATIM_SEARCH_URL = "https://nominatim.openstreetmap.org/search"
NOMINATIM_USER_AGENT = (
    "StarPilotHomeAssistant/0.1 (https://github.com/rapmarz16/starpilot-homeassistant)"
)
_COORD_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$"
)


@dataclass(frozen=True)
class ResolvedDestination:
    """Resolved navigation destination ready for StarPilot Galaxy."""

    name: str
    latitude: float
    longitude: float
    address: str | None = None


def resolve_zone_destination(
    hass: HomeAssistant, zone_id: str, *, name_override: str | None = None
) -> ResolvedDestination:
    """Resolve a Home Assistant zone entity (e.g. zone.home) to coordinates."""
    states = getattr(hass, "states", None)
    zone_state = states.get(zone_id) if states is not None else None
    if zone_state is None:
        raise HomeAssistantError(f"Zone '{zone_id}' not found")
    z_lat = zone_state.attributes.get("latitude")
    z_lon = zone_state.attributes.get("longitude")
    if not isinstance(z_lat, (int, float)) or not isinstance(z_lon, (int, float)):
        raise HomeAssistantError(
            f"Zone '{zone_id}' does not have valid latitude/longitude coordinates"
        )
    name = name_override or str(zone_state.attributes.get("friendly_name") or zone_id)
    return ResolvedDestination(name=name, latitude=float(z_lat), longitude=float(z_lon))


def _proximity_bias(
    hass: HomeAssistant, coordinator: Any | None = None
) -> tuple[float, float] | None:
    """Return (lat, lon) near the car or HA Home to prioritize local search results."""
    if coordinator is not None and getattr(coordinator, "data", None) is not None:
        nav = getattr(coordinator.data, "navigation_status", None)
        loc = nav.get("location") if isinstance(nav, dict) else None
        if (
            isinstance(loc, dict)
            and isinstance(loc.get("latitude"), (int, float))
            and isinstance(loc.get("longitude"), (int, float))
        ):
            return float(loc["latitude"]), float(loc["longitude"])

    states = getattr(hass, "states", None)
    home = states.get("zone.home") if states is not None else None
    if home is not None:
        h_lat = home.attributes.get("latitude")
        h_lon = home.attributes.get("longitude")
        if isinstance(h_lat, (int, float)) and isinstance(h_lon, (int, float)):
            return float(h_lat), float(h_lon)

    cfg = getattr(hass, "config", None)
    c_lat = getattr(cfg, "latitude", None)
    c_lon = getattr(cfg, "longitude", None)
    if isinstance(c_lat, (int, float)) and isinstance(c_lon, (int, float)):
        return float(c_lat), float(c_lon)
    return None


async def async_resolve_destination_query(
    hass: HomeAssistant,
    query: str,
    *,
    coordinator: Any | None = None,
    name_override: str | None = None,
) -> ResolvedDestination:
    """Resolve a free-text place/address, HA zone ID, or 'lat, lon' string."""
    cleaned = query.strip()
    if not cleaned:
        raise HomeAssistantError("Destination query cannot be empty")

    # 1. Direct Home Assistant zone ID (e.g. "zone.home", "zone.work")
    if cleaned.startswith("zone.") and " " not in cleaned:
        return resolve_zone_destination(hass, cleaned, name_override=name_override)

    # 2. Direct "lat, lon" coordinates
    coord_match = _COORD_RE.match(cleaned)
    if coord_match:
        lat = float(coord_match.group(1))
        lon = float(coord_match.group(2))
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            raise HomeAssistantError("Coordinates out of valid latitude/longitude range")
        return ResolvedDestination(
            name=name_override or f"{lat:.5f}, {lon:.5f}",
            latitude=lat,
            longitude=lon,
        )

    # 3. Free-text geocoding via OpenStreetMap Nominatim (prioritized near car/home)
    params: dict[str, str] = {
        "q": cleaned,
        "format": "jsonv2",
        "limit": "1",
        "addressdetails": "1",
    }
    bias = _proximity_bias(hass, coordinator)
    if bias is not None:
        b_lat, b_lon = bias
        delta = 0.45  # ~50 km local preference without hard-blocking distant destinations
        params["viewbox"] = (
            f"{b_lon - delta:.4f},{b_lat + delta:.4f},"
            f"{b_lon + delta:.4f},{b_lat - delta:.4f}"
        )

    session = async_get_clientsession(hass)
    try:
        async with asyncio.timeout(8):
            async with session.get(
                NOMINATIM_SEARCH_URL,
                params=params,
                headers={"User-Agent": NOMINATIM_USER_AGENT},
                allow_redirects=False,
            ) as resp:
                if resp.status != 200:
                    raise HomeAssistantError(
                        f"Address lookup failed with HTTP {resp.status}"
                    )
                results = await resp.json(content_type=None)
    except HomeAssistantError:
        raise
    except Exception as err:
        _LOGGER.debug("Nominatim lookup failed for '%s': %s", cleaned, err)
        raise HomeAssistantError(f"Unable to look up address '{cleaned}'") from err

    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise HomeAssistantError(f"No destination found for '{cleaned}'")

    top = results[0]
    try:
        lat = float(top["lat"])
        lon = float(top["lon"])
    except (KeyError, TypeError, ValueError) as err:
        raise HomeAssistantError(
            f"Address lookup returned invalid coordinates for '{cleaned}'"
        ) from err

    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        raise HomeAssistantError(f"Address lookup returned out-of-range coordinates for '{cleaned}'")

    display_name = str(top.get("display_name") or "").strip() or None
    raw_name = str(top.get("name") or "").strip()
    addr = top.get("address") if isinstance(top.get("address"), dict) else {}
    house = str(addr.get("house_number") or "").strip()
    road = str(addr.get("road") or "").strip()

    if name_override:
        short_name = name_override
    elif raw_name and raw_name != house:
        short_name = raw_name
    elif house and road:
        short_name = f"{house} {road}"
    elif road:
        short_name = road
    elif display_name:
        parts = [p.strip() for p in display_name.split(",") if p.strip()]
        if len(parts) >= 2 and parts[0].isdigit():
            short_name = f"{parts[0]} {parts[1]}"
        else:
            short_name = parts[0] if parts else cleaned
    else:
        short_name = cleaned

    return ResolvedDestination(
        name=short_name,
        latitude=lat,
        longitude=lon,
        address=display_name,
    )
