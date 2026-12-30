"""Lightweight destination resolution (HA zones, coordinates, and configurable Nominatim)."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import json
import logging
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_GEOCODER_PROXIMITY_BIAS,
    CONF_GEOCODER_URL,
    DEFAULT_GEOCODER_PROXIMITY_BIAS,
    DEFAULT_GEOCODER_URL,
    MAX_JSON_BYTES,
)

_LOGGER = logging.getLogger(__name__)

NOMINATIM_SEARCH_URL = DEFAULT_GEOCODER_URL
NOMINATIM_ATTRIBUTION = "© OpenStreetMap contributors"
NOMINATIM_USER_AGENT = (
    "StarPilotHomeAssistant/0.1 (https://github.com/rapmarz16/starpilot-homeassistant)"
)
_COORD_RE = re.compile(
    r"^\s*([+-]?\d+(?:\.\d+)?)\s*,\s*([+-]?\d+(?:\.\d+)?)\s*$"
)

# OSMF Nominatim usage policy compliance: <= 1 request/second + result caching
_MIN_REQUEST_INTERVAL = 1.1
_CACHE_MAX_ENTRIES = 64
_CACHE_TTL_SECONDS = 3600.0
_RATE_LOCK = asyncio.Lock()
_LAST_REQUEST_MONO: float = 0.0
_GEOCODE_CACHE: OrderedDict[tuple[str, str, str], tuple[float, ResolvedDestination]] = (
    OrderedDict()
)


@dataclass(frozen=True)
class ResolvedDestination:
    """Resolved navigation destination ready for StarPilot Galaxy."""

    name: str
    latitude: float
    longitude: float
    address: str | None = None


def clear_geocode_cache() -> None:
    """Reset the in-memory geocode cache and rate-limit clock (mainly for tests)."""
    global _LAST_REQUEST_MONO
    _GEOCODE_CACHE.clear()
    _LAST_REQUEST_MONO = 0.0


def _is_valid_coord(lat: Any, lon: Any) -> bool:
    if (
        isinstance(lat, bool)
        or isinstance(lon, bool)
        or not isinstance(lat, (int, float))
        or not isinstance(lon, (int, float))
    ):
        return False
    f_lat = float(lat)
    f_lon = float(lon)
    return (
        math.isfinite(f_lat)
        and math.isfinite(f_lon)
        and -90.0 <= f_lat <= 90.0
        and -180.0 <= f_lon <= 180.0
    )


def validate_geocoder_url(raw: str) -> str:
    """Validate an optional Nominatim-compatible geocoder URL (blank disables external lookup)."""
    cleaned = raw.strip()
    if not cleaned:
        return ""
    parsed = urlsplit(cleaned)
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        raise ValueError("Enter a valid http(s) geocoder URL or leave blank to disable")
    return cleaned


def resolve_zone_destination(
    hass: HomeAssistant, zone_id: str, *, name_override: str | None = None
) -> ResolvedDestination:
    """Resolve a Home Assistant zone entity (e.g. zone.home) to coordinates."""
    if not isinstance(zone_id, str):
        raise HomeAssistantError("Zone must be a Home Assistant zone entity ID")
    cleaned_zone = zone_id.strip()
    if not cleaned_zone.startswith("zone.") or " " in cleaned_zone or len(cleaned_zone) <= 5:
        raise HomeAssistantError("Zone must be a valid 'zone.*' entity ID")

    states = getattr(hass, "states", None)
    zone_state = states.get(cleaned_zone) if states is not None else None
    if zone_state is None:
        raise HomeAssistantError(f"Zone '{cleaned_zone}' not found")
    z_lat = zone_state.attributes.get("latitude")
    z_lon = zone_state.attributes.get("longitude")
    if not _is_valid_coord(z_lat, z_lon):
        raise HomeAssistantError(
            f"Zone '{cleaned_zone}' does not have valid latitude/longitude coordinates"
        )
    override = name_override.strip() if isinstance(name_override, str) and name_override.strip() else None
    name = override or str(zone_state.attributes.get("friendly_name") or cleaned_zone)
    return ResolvedDestination(name=name, latitude=float(z_lat), longitude=float(z_lon))


def _proximity_bias(
    hass: HomeAssistant, coordinator: Any | None = None
) -> tuple[float, float] | None:
    """Return a coarsened (lat, lon) (~11 km grid) near car/home to prioritize local search."""
    if coordinator is not None and getattr(coordinator, "data", None) is not None:
        nav = getattr(coordinator.data, "navigation_status", None)
        loc = nav.get("location") if isinstance(nav, dict) else None
        if isinstance(loc, dict) and _is_valid_coord(
            loc.get("latitude"), loc.get("longitude")
        ):
            return round(float(loc["latitude"]), 1), round(float(loc["longitude"]), 1)

    states = getattr(hass, "states", None)
    home = states.get("zone.home") if states is not None else None
    if home is not None:
        h_lat = home.attributes.get("latitude")
        h_lon = home.attributes.get("longitude")
        if _is_valid_coord(h_lat, h_lon):
            return round(float(h_lat), 1), round(float(h_lon), 1)

    cfg = getattr(hass, "config", None)
    c_lat = getattr(cfg, "latitude", None)
    c_lon = getattr(cfg, "longitude", None)
    if _is_valid_coord(c_lat, c_lon):
        return round(float(c_lat), 1), round(float(c_lon), 1)
    return None


def _geocoder_settings(coordinator: Any | None) -> tuple[str, bool]:
    """Read geocoder URL and proximity-bias preference from entry options."""
    entry = getattr(coordinator, "entry", None)
    options = getattr(entry, "options", None) if entry is not None else None
    if isinstance(options, dict):
        raw_url = options.get(CONF_GEOCODER_URL, DEFAULT_GEOCODER_URL)
        url = str(raw_url).strip() if raw_url is not None else ""
        use_bias = bool(
            options.get(CONF_GEOCODER_PROXIMITY_BIAS, DEFAULT_GEOCODER_PROXIMITY_BIAS)
        )
        return url, use_bias
    return DEFAULT_GEOCODER_URL, DEFAULT_GEOCODER_PROXIMITY_BIAS


async def _read_bounded_json(resp: Any) -> Any:
    """Safely parse JSON up to MAX_JSON_BYTES without unbounded memory growth."""
    content = getattr(resp, "content", None)
    if content is not None and hasattr(content, "iter_chunked"):
        headers = getattr(resp, "headers", None)
        content_len = headers.get("Content-Length") if headers is not None else None
        if content_len and str(content_len).isdigit() and int(content_len) > MAX_JSON_BYTES:
            raise HomeAssistantError("Address lookup response exceeded safety size limit")
        buf = bytearray()
        async for chunk in content.iter_chunked(65536):
            buf.extend(chunk)
            if len(buf) > MAX_JSON_BYTES:
                raise HomeAssistantError("Address lookup response exceeded safety size limit")
        if buf:
            return json.loads(buf.decode("utf-8"))
    return await resp.json(content_type=None)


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
    override = (
        name_override.strip()
        if isinstance(name_override, str) and name_override.strip()
        else None
    )

    # 1. Direct Home Assistant zone ID (e.g. "zone.home", "zone.work")
    if cleaned.startswith("zone.") and " " not in cleaned:
        return resolve_zone_destination(hass, cleaned, name_override=override)

    # 2. Direct "lat, lon" coordinates
    coord_match = _COORD_RE.match(cleaned)
    if coord_match:
        lat = float(coord_match.group(1))
        lon = float(coord_match.group(2))
        if not _is_valid_coord(lat, lon):
            raise HomeAssistantError("Coordinates out of valid latitude/longitude range")
        return ResolvedDestination(
            name=override or f"{lat:.5f}, {lon:.5f}",
            latitude=lat,
            longitude=lon,
        )

    # 3. Free-text geocoding via configurable Nominatim endpoint
    geocoder_url, use_bias = _geocoder_settings(coordinator)
    if not geocoder_url:
        raise HomeAssistantError(
            "External address lookup is disabled in StarPilot options; "
            "use a Home Assistant zone (e.g. zone.home) or 'lat, lon' coordinates"
        )
    try:
        geocoder_url = validate_geocoder_url(geocoder_url)
    except ValueError as err:
        raise HomeAssistantError(str(err)) from err

    params: dict[str, str] = {
        "q": cleaned,
        "format": "jsonv2",
        "limit": "1",
        "addressdetails": "1",
    }
    viewbox = ""
    if use_bias:
        bias = _proximity_bias(hass, coordinator)
        if bias is not None:
            b_lat, b_lon = bias
            delta = 0.45  # ~50 km local preference around coarsened ~11 km center
            min_lon = max(-180.0, b_lon - delta)
            max_lon = min(180.0, b_lon + delta)
            min_lat = max(-90.0, b_lat - delta)
            max_lat = min(90.0, b_lat + delta)
            viewbox = f"{min_lon:.2f},{max_lat:.2f},{max_lon:.2f},{min_lat:.2f}"
            params["viewbox"] = viewbox

    cache_key = (geocoder_url, cleaned.casefold(), viewbox)
    now_mono = time.monotonic()
    cached_entry = _GEOCODE_CACHE.get(cache_key)
    if cached_entry is not None:
        cached_at, cached_dest = cached_entry
        if (now_mono - cached_at) <= _CACHE_TTL_SECONDS:
            _GEOCODE_CACHE.move_to_end(cache_key)
            if override:
                return ResolvedDestination(
                    name=override,
                    latitude=cached_dest.latitude,
                    longitude=cached_dest.longitude,
                    address=cached_dest.address,
                )
            return cached_dest
        _GEOCODE_CACHE.pop(cache_key, None)

    session = async_get_clientsession(hass)
    if session is None:
        raise HomeAssistantError("HTTP client session is unavailable for address lookup")

    global _LAST_REQUEST_MONO
    async with _RATE_LOCK:
        elapsed = time.monotonic() - _LAST_REQUEST_MONO
        if _LAST_REQUEST_MONO > 0 and elapsed < _MIN_REQUEST_INTERVAL:
            await asyncio.sleep(_MIN_REQUEST_INTERVAL - elapsed)
        _LAST_REQUEST_MONO = time.monotonic()
        try:
            async with asyncio.timeout(8):
                async with session.get(
                    geocoder_url,
                    params=params,
                    headers={"User-Agent": NOMINATIM_USER_AGENT},
                    allow_redirects=False,
                ) as resp:
                    if resp.status == 429:
                        raise HomeAssistantError(
                            "Address lookup is temporarily rate-limited; please try again shortly"
                        )
                    if resp.status != 200:
                        raise HomeAssistantError(
                            f"Address lookup failed with HTTP {resp.status}"
                        )
                    results = await _read_bounded_json(resp)
        except HomeAssistantError:
            raise
        except Exception as err:
            _LOGGER.debug("External address lookup failed (%s)", type(err).__name__)
            raise HomeAssistantError("Unable to look up that address") from err

    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise HomeAssistantError("No destination found for that address")

    top = results[0]
    try:
        lat = float(top["lat"])
        lon = float(top["lon"])
    except (KeyError, TypeError, ValueError) as err:
        raise HomeAssistantError(
            "Address lookup returned invalid coordinates"
        ) from err

    if not _is_valid_coord(lat, lon):
        raise HomeAssistantError("Address lookup returned out-of-range coordinates")

    display_name = str(top.get("display_name") or "").strip() or None
    raw_name = str(top.get("name") or "").strip()
    addr = top.get("address") if isinstance(top.get("address"), dict) else {}
    house = str(addr.get("house_number") or "").strip()
    road = str(addr.get("road") or "").strip()

    if raw_name and raw_name != house:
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

    resolved_base = ResolvedDestination(
        name=short_name,
        latitude=lat,
        longitude=lon,
        address=display_name,
    )
    _GEOCODE_CACHE[cache_key] = (time.monotonic(), resolved_base)
    _GEOCODE_CACHE.move_to_end(cache_key)
    while len(_GEOCODE_CACHE) > _CACHE_MAX_ENTRIES:
        _GEOCODE_CACHE.popitem(last=False)

    if override:
        return ResolvedDestination(
            name=override,
            latitude=lat,
            longitude=lon,
            address=display_name,
        )
    return resolved_base
