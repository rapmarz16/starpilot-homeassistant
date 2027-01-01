"""Sensor platform for the StarPilot integration."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
import math
from typing import Any

from homeassistant.components.sensor import (
    RestoreSensor,
    SensorDeviceClass,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    EntityCategory,
    PERCENTAGE,
    UnitOfElectricPotential,
    UnitOfLength,
    UnitOfTemperature,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .const import MIN_12V_BUS_VOLTAGE
from .coordinator import StarPilotData, StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


def _dict(parent: Any, key: str) -> dict[str, Any]:
    """Safely extract a nested dict even if the JSON value is null."""
    if isinstance(parent, dict):
        val = parent.get(key)
        if isinstance(val, dict):
            return val
    return {}


def _finite_float(value: Any) -> float | None:
    """Return finite float, rejecting booleans, NaN, Inf, and non-numeric strings."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    fval = float(value)
    return fval if math.isfinite(fval) else None


def _int_or_none(value: Any) -> int | None:
    fval = _finite_float(value)
    if fval is not None:
        return int(round(fval))
    return None


def _meters_to_km(value: Any) -> float | None:
    fval = _finite_float(value)
    if fval is not None:
        return round(fval / 1000.0, 2)
    return None


def _seconds_to_minutes(value: Any) -> float | None:
    fval = _finite_float(value)
    if fval is not None:
        return round(fval / 60.0, 1)
    return None


def _total_engaged_percent(data: StarPilotData) -> float | None:
    totals = _dict(data.drive_stats, "totals")
    dur = _finite_float(totals.get("durationSeconds"))
    eng = _finite_float(totals.get("engagedSeconds"))
    if dur is not None and dur > 0 and eng is not None:
        return round(100.0 * eng / dur, 1)
    return None


def _storage_percent(storage: dict[str, Any] | None) -> float | None:
    if not isinstance(storage, dict):
        return None
    used = _finite_float(storage.get("usedGiB"))
    total = _finite_float(storage.get("totalGiB"))
    if used is not None and total is not None and total > 0:
        return round(100.0 * used / total, 1)
    return None


def _resolve_active_model(data: StarPilotData) -> str | None:
    models = data.model_status
    if not isinstance(models, dict) or not models:
        return None
    model_id = models.get("loadedId") or models.get("requestedId")
    if not isinstance(model_id, str) or not model_id:
        return None
    catalog = models.get("catalog")
    if isinstance(catalog, list):
        for item in catalog:
            if isinstance(item, dict) and item.get("id") == model_id:
                name = item.get("name")
                if isinstance(name, str) and name:
                    return name
    return model_id


def _safe_int_ms(value: Any) -> int:
    fval = _finite_float(value)
    if fval is not None and fval > 0:
        return int(fval)
    return 0


def _latest_sentry_event(data: StarPilotData) -> dict[str, Any] | None:
    events = data.sentry_events.get("events") if isinstance(data.sentry_events, dict) else None
    if not isinstance(events, list) or not events:
        return None
    valid = [e for e in events if isinstance(e, dict)]
    if not valid:
        return None
    return max(valid, key=lambda e: _safe_int_ms(e.get("systemTimeMs")))


def _iso_utc(ts: Any, *, is_ms: bool = False) -> str | None:
    """Safely convert a Unix timestamp (s or ms) to ISO-8601 UTC without crashing."""
    fval = _finite_float(ts)
    if fval is None or fval <= 0:
        return None
    secs = fval / 1000.0 if is_ms else fval
    if secs <= 0 or secs >= 4_102_444_800.0:  # cap at year 2100
        return None
    try:
        return datetime.fromtimestamp(secs, UTC).isoformat()
    except (OSError, OverflowError, ValueError):
        return None


def _updater_status_value(data: StarPilotData) -> str | None:
    updater = _dict(data.software_status, "updater")
    if not updater:
        return None
    fast = _dict(updater, "fast")
    stage = fast.get("stage")
    if stage in (
        "preparing",
        "fetching",
        "validating",
        "applying",
        "agnos",
        "submodules",
        "rebooting",
        "finalizing",
    ):
        pct = fast.get("percent")
        if isinstance(pct, (int, float)):
            return f"{stage} ({int(max(0, min(100, pct)))}%)"
        return str(stage)
    check = _dict(fast, "check")
    if check.get("state") == "checking":
        return "checking"
    raw_state = updater.get("state")
    if isinstance(raw_state, str) and raw_state.strip():
        cleaned = raw_state.strip()
        if cleaned.lower() != "idle":
            return cleaned
    if updater.get("finalizedUpdateReady"):
        return "update_ready"
    if updater.get("targetChangeFound"):
        return "update_available"
    if isinstance(raw_state, str) and raw_state.strip().lower() == "idle":
        return "up_to_date"
    return None


def _updater_status_attrs(data: StarPilotData) -> dict[str, Any] | None:
    updater = _dict(data.software_status, "updater")
    if not updater:
        return None
    fast = _dict(updater, "fast")
    check = _dict(fast, "check")
    return {
        "raw_state": updater.get("state"),
        "target_branch": updater.get("targetBranch"),
        "last_checked": _iso_utc(updater.get("lastCheckedAt") or check.get("completedAt")),
        "last_fetch": _iso_utc(updater.get("lastFetchAt")),
        "last_updated": _iso_utc(updater.get("lastSuccessAt")),
        "target_change_found": updater.get("targetChangeFound"),
        "finalized_update_ready": updater.get("finalizedUpdateReady"),
        "failed_count": updater.get("failedCount"),
        "detail": fast.get("detail") or check.get("detail"),
        "fast_stage": fast.get("stage"),
        "fast_percent": fast.get("percent"),
        "check_state": check.get("state"),
        "check_detail": check.get("detail"),
    }


def _nav_state_value(data: StarPilotData) -> str | None:
    nav = data.navigation_status
    if not isinstance(nav, dict) or not nav:
        return None
    if isinstance(nav.get("status"), str) and nav["status"]:
        return nav["status"]
    if nav.get("destination"):
        return "guiding"
    return "idle"


@dataclass(frozen=True, kw_only=True)
class StarPilotSensorEntityDescription(SensorEntityDescription):
    """Describe a StarPilot sensor entity."""

    value_fn: Callable[[StarPilotData], Any]
    attrs_fn: Callable[[StarPilotData], dict[str, Any] | None] | None = None
    has_data_fn: Callable[[StarPilotData], bool] | None = None
    persist_offline: bool = True


SENSOR_DESCRIPTIONS: tuple[StarPilotSensorEntityDescription, ...] = (
    # --- Device / Connectivity status ---
    StarPilotSensorEntityDescription(
        key="vehicle_state",
        translation_key="vehicle_state",
        icon="mdi:car-connected",
        value_fn=lambda d: d.vehicle_state,
        persist_offline=False,
    ),
    StarPilotSensorEntityDescription(
        key="active_connection",
        translation_key="active_connection",
        icon="mdi:lan-connect",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: d.active_endpoint,
        persist_offline=True,
    ),
    StarPilotSensorEntityDescription(
        key="last_seen",
        translation_key="last_seen",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: d.last_seen,
        persist_offline=True,
    ),
    # --- Pillar 1: Driving Insights & Habits ---
    StarPilotSensorEntityDescription(
        key="total_distance",
        translation_key="total_distance",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=1,
        icon="mdi:map-marker-distance",
        value_fn=lambda d: _meters_to_km(_dict(d.drive_stats, "totals").get("distanceMeters")),
        attrs_fn=lambda d: {
            "personal_records": d.drive_stats.get("records"),
            "models": d.drive_stats.get("models"),
            "analysis_state": _dict(d.drive_stats, "analysis").get("state"),
            "cached_routes": _dict(d.drive_stats, "coverage").get("cachedRoutes"),
        }
        if d.drive_stats
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="total_duration",
        translation_key="total_duration",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=1,
        icon="mdi:clock-outline",
        value_fn=lambda d: _seconds_to_minutes(
            _dict(d.drive_stats, "totals").get("durationSeconds")
        ),
    ),
    StarPilotSensorEntityDescription(
        key="total_drives",
        translation_key="total_drives",
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=0,
        icon="mdi:counter",
        value_fn=lambda d: _int_or_none(_dict(d.drive_stats, "totals").get("drives")),
    ),
    StarPilotSensorEntityDescription(
        key="total_engaged_percent",
        translation_key="total_engaged_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:steering",
        value_fn=_total_engaged_percent,
    ),
    StarPilotSensorEntityDescription(
        key="total_aol_percent",
        translation_key="total_aol_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:road-variant",
        value_fn=lambda d: _finite_float(_dict(d.drive_stats, "totals").get("aolPercent")),
    ),
    StarPilotSensorEntityDescription(
        key="week_distance",
        translation_key="week_distance",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=1,
        icon="mdi:calendar-week",
        value_fn=lambda d: _meters_to_km(_dict(d.drive_stats, "week").get("distanceMeters")),
        attrs_fn=lambda d: {"daily": _dict(d.drive_stats, "week").get("days")}
        if _dict(d.drive_stats, "week")
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="week_duration",
        translation_key="week_duration",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=1,
        icon="mdi:timer-outline",
        value_fn=lambda d: _seconds_to_minutes(
            _dict(d.drive_stats, "week").get("durationSeconds")
        ),
    ),
    StarPilotSensorEntityDescription(
        key="week_drives",
        translation_key="week_drives",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        icon="mdi:car-multiple",
        value_fn=lambda d: _int_or_none(_dict(d.drive_stats, "week").get("drives")),
    ),
    StarPilotSensorEntityDescription(
        key="week_engaged_percent",
        translation_key="week_engaged_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:steering",
        value_fn=lambda d: _finite_float(_dict(d.drive_stats, "week").get("engagedPercent")),
    ),
    StarPilotSensorEntityDescription(
        key="week_aol_percent",
        translation_key="week_aol_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:road-variant",
        value_fn=lambda d: _finite_float(_dict(d.drive_stats, "week").get("aolPercent")),
    ),
    StarPilotSensorEntityDescription(
        key="last_drive_distance",
        translation_key="last_drive_distance",
        device_class=SensorDeviceClass.DISTANCE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfLength.KILOMETERS,
        suggested_display_precision=2,
        icon="mdi:map-marker-path",
        value_fn=lambda d: _meters_to_km(_dict(d.drive_stats, "lastDrive").get("distanceMeters")),
        attrs_fn=lambda d: {
            "route_id": ld.get("routeId"),
            "start_time": _iso_utc(ld.get("startTime")),
            "end_time": _iso_utc(ld.get("endTime")),
            "complete": ld.get("complete"),
            "model": ld.get("model"),
        }
        if (ld := _dict(d.drive_stats, "lastDrive"))
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="last_drive_duration",
        translation_key="last_drive_duration",
        device_class=SensorDeviceClass.DURATION,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=1,
        icon="mdi:timer",
        value_fn=lambda d: _seconds_to_minutes(
            _dict(d.drive_stats, "lastDrive").get("durationSeconds")
        ),
    ),
    StarPilotSensorEntityDescription(
        key="last_drive_engaged_percent",
        translation_key="last_drive_engaged_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:steering",
        value_fn=lambda d: _finite_float(_dict(d.drive_stats, "lastDrive").get("engagedPercent")),
    ),
    StarPilotSensorEntityDescription(
        key="last_drive_aol_percent",
        translation_key="last_drive_aol_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        icon="mdi:road-variant",
        value_fn=lambda d: _finite_float(_dict(d.drive_stats, "lastDrive").get("aolPercent")),
    ),
    StarPilotSensorEntityDescription(
        key="last_drive_distracted",
        translation_key="last_drive_distracted",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        icon="mdi:eye-off-outline",
        value_fn=lambda d: _int_or_none(_dict(d.drive_stats, "lastDrive").get("distractedMoments")),
    ),
    StarPilotSensorEntityDescription(
        key="last_drive_unresponsive",
        translation_key="last_drive_unresponsive",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        icon="mdi:alert-circle-outline",
        value_fn=lambda d: _int_or_none(_dict(d.drive_stats, "lastDrive").get("unresponsiveMoments")),
    ),
    StarPilotSensorEntityDescription(
        key="last_drive_model",
        translation_key="last_drive_model",
        icon="mdi:brain",
        value_fn=lambda d: _dict(d.drive_stats, "lastDrive").get("model"),
    ),
    # --- Pillar 2: Device & Vehicle Health ---
    StarPilotSensorEntityDescription(
        key="battery_voltage",
        translation_key="battery_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        suggested_display_precision=2,
        icon="mdi:car-battery",
        value_fn=lambda d: _finite_float(d.system_summary.get("batteryVoltage")),
        attrs_fn=lambda d: {
            "power_source": "vehicle_12v"
            if bv > MIN_12V_BUS_VOLTAGE
            else "usb_5v"
        }
        if (bv := _finite_float(d.system_summary.get("batteryVoltage"))) is not None
        and bv > 0
        else None,
        persist_offline=True,
    ),
    StarPilotSensorEntityDescription(
        key="cpu_temp",
        translation_key="cpu_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _finite_float(_dict(d.system_summary, "vitals").get("cpuTempC")),
        persist_offline=False,
    ),
    StarPilotSensorEntityDescription(
        key="gpu_temp",
        translation_key="gpu_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda d: _finite_float(_dict(d.system_summary, "vitals").get("gpuTempC")),
        persist_offline=False,
    ),
    StarPilotSensorEntityDescription(
        key="hotspot_temp",
        translation_key="hotspot_temp",
        device_class=SensorDeviceClass.TEMPERATURE,
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        value_fn=lambda d: _finite_float(_dict(d.system_summary, "vitals").get("hotspotTempC")),
        persist_offline=False,
    ),
    StarPilotSensorEntityDescription(
        key="cpu_percent",
        translation_key="cpu_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:cpu-64-bit",
        value_fn=lambda d: _finite_float(d.system_summary.get("cpuPercent")),
        persist_offline=False,
    ),
    StarPilotSensorEntityDescription(
        key="memory_percent",
        translation_key="memory_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:memory",
        value_fn=lambda d: _finite_float(_dict(d.system_summary, "memory").get("percent")),
        attrs_fn=lambda d: {
            "used_mib": mem.get("usedMiB"),
            "available_mib": mem.get("availableMiB"),
            "total_mib": mem.get("totalMiB"),
        }
        if (mem := _dict(d.system_summary, "memory"))
        else None,
        persist_offline=False,
    ),
    StarPilotSensorEntityDescription(
        key="storage_used_percent",
        translation_key="storage_used_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:harddisk",
        value_fn=lambda d: (
            d.native_storage_used_percent
            if d.storage_source == "native" and d.native_storage_used_percent is not None
            else _storage_percent(_dict(d.system_summary, "storage"))
            if _dict(d.system_summary, "storage")
            else d.native_storage_used_percent
        ),
        attrs_fn=lambda d: {
            "used_gib": st.get("usedGiB"),
            "free_gib": st.get("freeGiB"),
            "total_gib": st.get("totalGiB"),
        }
        if d.storage_source != "native" and (st := _dict(d.system_summary, "storage"))
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="recording_storage_used_percent",
        translation_key="recording_storage_used_percent",
        state_class=SensorStateClass.MEASUREMENT,
        native_unit_of_measurement=PERCENTAGE,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        entity_registry_enabled_default=False,
        icon="mdi:sd",
        value_fn=lambda d: _storage_percent(_dict(d.system_summary, "recordingStorage")),
        attrs_fn=lambda d: {
            "used_gib": rec.get("usedGiB"),
            "free_gib": rec.get("freeGiB"),
            "total_gib": rec.get("totalGiB"),
        }
        if (rec := _dict(d.system_summary, "recordingStorage"))
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="active_model",
        translation_key="active_model",
        icon="mdi:brain",
        value_fn=_resolve_active_model,
        attrs_fn=lambda d: {
            "loaded_id": d.model_status.get("loadedId"),
            "requested_id": d.model_status.get("requestedId"),
            "variant": d.model_status.get("variant"),
            "health": d.model_status.get("health"),
            "pending_next_start": d.model_status.get("pendingNextStart"),
        }
        if d.model_status
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="software_branch",
        translation_key="software_branch",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:source-branch",
        value_fn=lambda d: _dict(d.software_status, "installed").get("branch"),
        attrs_fn=lambda d: {
            "version": _dict(d.software_status, "installed").get("version"),
            "display_version": _dict(d.software_status, "installed").get("displayVersion"),
            "commit": _dict(d.software_status, "installed").get("commit"),
            "target_branch": _dict(d.software_status, "updater").get("targetBranch"),
            "updater_state": _dict(d.software_status, "updater").get("state"),
        }
        if d.software_status
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="updater_status",
        translation_key="updater_status",
        icon="mdi:update",
        value_fn=_updater_status_value,
        attrs_fn=_updater_status_attrs,
    ),
    StarPilotSensorEntityDescription(
        key="crash_report_count",
        translation_key="crash_report_count",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:bug-outline",
        value_fn=lambda d: _int_or_none(d.crash_reports.get("reportCount")),
        attrs_fn=lambda d: {
            "storage_bytes": d.crash_reports.get("storageBytes"),
            "latest_report": d.crash_reports["reports"][0].get("name")
            if isinstance(d.crash_reports.get("reports"), list)
            and d.crash_reports["reports"]
            and isinstance(d.crash_reports["reports"][0], dict)
            else None,
        }
        if d.crash_reports
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="map_status",
        translation_key="map_status",
        entity_category=EntityCategory.DIAGNOSTIC,
        icon="mdi:map-check-outline",
        value_fn=lambda d: d.map_status.get("state"),
        attrs_fn=lambda d: {
            "road_status": d.map_status.get("roadStatus"),
            "gps_source": d.map_status.get("gpsSource"),
            "tile_loaded": d.map_status.get("tileLoaded"),
            "offline_operation": d.map_operation or None,
        }
        if d.map_status
        else None,
    ),
    # --- Pillar 3: Navigation ---
    StarPilotSensorEntityDescription(
        key="navigation_status",
        translation_key="navigation_status",
        icon="mdi:navigation-variant-outline",
        value_fn=_nav_state_value,
        attrs_fn=lambda d: {
            "enabled": d.navigation_status.get("enabled"),
            "active_route_source": d.navigation_status.get("activeRouteSource"),
            "turn_slowdown_percent": d.navigation_status.get("turnSlowdownPercent"),
            "instruction": d.navigation_status.get("instruction"),
        }
        if d.navigation_status
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="navigation_destination",
        translation_key="navigation_destination",
        icon="mdi:map-marker-star",
        value_fn=lambda d: _dict(d.navigation_status, "destination").get("name"),
        attrs_fn=lambda d: {
            "latitude": dest.get("latitude"),
            "longitude": dest.get("longitude"),
            "address": dest.get("address"),
        }
        if (dest := _dict(d.navigation_status, "destination"))
        else None,
        has_data_fn=lambda d: bool(d.navigation_status),
    ),
    StarPilotSensorEntityDescription(
        key="eta_home",
        translation_key="eta_home",
        device_class=SensorDeviceClass.DURATION,
        native_unit_of_measurement=UnitOfTime.MINUTES,
        suggested_display_precision=0,
        icon="mdi:home-clock-outline",
        value_fn=lambda d: (
            max(1, round(d.eta_home_seconds / 60.0))
            if d.online and d.eta_home_seconds is not None and d.eta_home_seconds > 0
            else 0
            if d.online and d.eta_home_seconds == 0
            else None
        ),
        attrs_fn=lambda d: {
            "eta_seconds": round(d.eta_home_seconds)
            if d.eta_home_seconds is not None
            else None,
            "source": d.eta_home_source,
            "distance_to_home_km": (
                round(d.distance_to_home_m / 1000.0, 2)
                if d.distance_to_home_m is not None
                else None
            ),
        }
        if d.online and d.eta_home_seconds is not None
        else None,
        persist_offline=False,
    ),
    # --- Pillar 4: Sentry Mode ---
    StarPilotSensorEntityDescription(
        key="sentry_event_count",
        translation_key="sentry_event_count",
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        icon="mdi:shield-car",
        value_fn=lambda d: (
            _int_or_none(d.sentry_events.get("totalCount"))
            if d.sentry_events.get("totalCount") is not None
            else len(d.sentry_events["events"])
            if isinstance(d.sentry_events.get("events"), list)
            else None
        ),
        attrs_fn=lambda d: {
            "storage_bytes": d.sentry_events.get("storageBytes"),
            "capacity": d.sentry_events.get("capacity"),
            "warnings": (
                _int_or_none(d.sentry_events.get("warningCount"))
                if d.sentry_events.get("warningCount") is not None
                else sum(
                    1
                    for e in (d.sentry_events.get("events") or [])
                    if isinstance(e, dict) and e.get("kind") == "warning"
                )
            ),
            "alarms": (
                _int_or_none(d.sentry_events.get("alarmCount"))
                if d.sentry_events.get("alarmCount") is not None
                else sum(
                    1
                    for e in (d.sentry_events.get("events") or [])
                    if isinstance(e, dict) and e.get("kind") == "alarm"
                )
            ),
            "battery_events": (
                _int_or_none(d.sentry_events.get("batteryCount"))
                if d.sentry_events.get("batteryCount") is not None
                else sum(
                    1
                    for e in (d.sentry_events.get("events") or [])
                    if isinstance(e, dict) and e.get("kind") == "battery"
                )
            ),
        }
        if d.sentry_events
        else None,
    ),
    StarPilotSensorEntityDescription(
        key="latest_sentry_event",
        translation_key="latest_sentry_event",
        icon="mdi:shield-alert-outline",
        value_fn=lambda d: (_latest_sentry_event(d) or {}).get("kind"),
        attrs_fn=lambda d: (
            {
                "event_id": ev.get("eventId"),
                "timestamp": _iso_utc(ev.get("systemTimeMs"), is_ms=True),
                "images": ev.get("images", []),
                "simulated": ev.get("simulated", False),
            }
            if (ev := _latest_sentry_event(d)) is not None
            else None
        ),
        has_data_fn=lambda d: isinstance(d.sentry_events, dict)
        and "events" in d.sentry_events,
    ),
)

_RESTORE_SKIP_ATTRS = frozenset(
    {
        "friendly_name",
        "icon",
        "unit_of_measurement",
        "device_class",
        "state_class",
        "attribution",
    }
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up StarPilot sensors from a config entry."""
    coordinator = entry.runtime_data
    async_add_entities(
        StarPilotSensor(coordinator, description)
        for description in SENSOR_DESCRIPTIONS
    )


class StarPilotSensor(StarPilotEntity, RestoreSensor):
    """Representation of a StarPilot sensor with offline value & attribute restoration."""

    entity_description: StarPilotSensorEntityDescription

    def __init__(
        self,
        coordinator: StarPilotDataUpdateCoordinator,
        description: StarPilotSensorEntityDescription,
    ) -> None:
        super().__init__(coordinator, f"sensor_{description.key}")
        self.entity_description = description
        self._restored_value: Any = None
        self._restored_attrs: dict[str, Any] = {}

    async def async_added_to_hass(self) -> None:
        """Restore last-known value and attributes across HA restarts when car is off."""
        await super().async_added_to_hass()
        if not self.entity_description.persist_offline:
            return
        last_sensor_data = await self.async_get_last_sensor_data()
        if last_sensor_data is not None and last_sensor_data.native_value is not None:
            self._restored_value = last_sensor_data.native_value
        last_state = await self.async_get_last_state()
        if last_state is not None and last_state.attributes:
            self._restored_attrs = {
                k: v
                for k, v in last_state.attributes.items()
                if k not in _RESTORE_SKIP_ATTRS
            }

    def _has_fresh_empty_online_data(self, data: StarPilotData | None) -> bool:
        """Return True when online data explicitly confirms this field is cleared/empty."""
        if data is None or not data.online:
            return False
        has_fn = self.entity_description.has_data_fn
        return bool(has_fn(data)) if has_fn is not None else False

    @property
    def native_value(self) -> Any:
        """Return live coordinator value, falling back to restored value while offline."""
        data = self.coordinator.data
        if data is not None:
            val = self.entity_description.value_fn(data)
            if val is not None:
                return val
            if not self.entity_description.persist_offline:
                return None
            if self._has_fresh_empty_online_data(data):
                self._restored_value = None
                self._restored_attrs = {}
                return None
        if self.entity_description.persist_offline:
            return self._restored_value
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return live attributes, falling back to restored attributes while offline."""
        if self.entity_description.attrs_fn is None:
            return None
        data = self.coordinator.data
        if data is not None:
            attrs = self.entity_description.attrs_fn(data)
            if attrs is not None:
                return {k: v for k, v in attrs.items() if v is not None}
            if self._has_fresh_empty_online_data(data):
                self._restored_value = None
                self._restored_attrs = {}
                return None
        if self.entity_description.persist_offline and self._restored_attrs:
            return dict(self._restored_attrs)
        return None
