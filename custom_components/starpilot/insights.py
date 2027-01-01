"""Pure-Python journey ETA tracking, health alert hysteresis, and drive-event helpers."""

from __future__ import annotations

from dataclasses import dataclass
import math
from typing import Any

from .const import MIN_12V_BUS_VOLTAGE, STATE_DRIVING, STATE_PARKED

EARTH_RADIUS_M = 6_371_000.0
MIN_HOME_RADIUS_M = 100.0
LEAVE_MARGIN_M = 150.0
ROAD_DISTANCE_FACTOR = 1.3
CLOSING_WINDOW_SECONDS = 180.0
CLOSING_MIN_SPAN_SECONDS = 45.0
CLOSING_MIN_SPEED_MPS = 3.0
CLOSING_BACKTRACK_TOLERANCE_M = 30.0
ARRIVING_RESET_SECONDS = 1200.0
MAX_NAV_ETA_SECONDS = 604_800.0

HOT_TEMP_C = 95.0
COOL_TEMP_C = 85.0
HOT_HOLD_SECONDS = 120.0

BATTERY_HOLD_SECONDS = 600.0
BATTERY_RECOVERY_VOLTS = 0.3

LOW_STORAGE_GIB = 2.0
OK_STORAGE_GIB = 4.0
STORAGE_HOLD_SECONDS = 600.0


def _finite(
    value: Any,
    *,
    low: float = -math.inf,
    high: float = math.inf,
) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        fval = float(value)
    except OverflowError:
        return None
    if not math.isfinite(fval) or not (low <= fval <= high):
        return None
    return fval


def _coords(obj: Any) -> tuple[float, float] | None:
    if not isinstance(obj, dict):
        return None
    lat = _finite(obj.get("latitude"), low=-90.0, high=90.0)
    lon = _finite(obj.get("longitude"), low=-180.0, high=180.0)
    if lat is None or lon is None:
        return None
    return (lat, lon)


def haversine_meters(a: tuple[float, float], b: tuple[float, float]) -> float:
    """Compute great-circle distance in meters between two (lat, lon) points."""
    lat1, lat2 = math.radians(a[0]), math.radians(b[0])
    dlat = lat2 - lat1
    dlon = math.radians(b[1] - a[1])
    h = (
        math.sin(dlat / 2.0) ** 2
        + math.cos(lat1) * math.cos(lat2) * math.sin(dlon / 2.0) ** 2
    )
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(h)))


@dataclass(frozen=True)
class JourneySnapshot:
    """Current home-approach state derived from live GPS and navigation."""

    away: bool | None = None
    arriving: bool = False
    eta_seconds: float | None = None
    eta_source: str | None = None
    distance_to_home_m: float | None = None


class JourneyTracker:
    """Track ETA to home and arriving state with hysteresis (zero HA dependencies)."""

    def __init__(self) -> None:
        self.away: bool | None = None
        self.arriving: bool = False
        self.eta_seconds: float | None = None
        self.eta_source: str | None = None
        self.distance_to_home_m: float | None = None
        self._samples: list[tuple[float, float]] = []
        self._announced_at: float | None = None
        self._announced_distance_m: float = 0.0

    def snapshot(self) -> JourneySnapshot:
        """Return immutable snapshot of the current journey state."""
        return JourneySnapshot(
            away=self.away,
            arriving=self.arriving,
            eta_seconds=self.eta_seconds,
            eta_source=self.eta_source,
            distance_to_home_m=self.distance_to_home_m,
        )

    def reset_offline(self) -> JourneySnapshot:
        """Clear live ETA/arriving state when the vehicle goes offline."""
        self.arriving = False
        self.eta_seconds = None
        self.eta_source = None
        self._samples.clear()
        self._announced_at = None
        self._announced_distance_m = 0.0
        return self.snapshot()

    def _estimate_eta(
        self,
        now_mono: float,
        *,
        nav: dict[str, Any],
        home_center: tuple[float, float],
        edge_m: float,
        gap_m: float,
    ) -> tuple[float | None, str | None]:
        dest_coords = _coords(nav.get("destination"))
        if dest_coords is not None:
            if haversine_meters(dest_coords, home_center) > edge_m:
                # Active navigation points somewhere other than home; avoid false arrival.
                return None, None
            instruction = nav.get("instruction")
            rem = (
                _finite(
                    instruction.get("remainingDurationSeconds"),
                    low=0.0,
                    high=MAX_NAV_ETA_SECONDS,
                )
                if isinstance(instruction, dict)
                else None
            )
            if rem is None:
                rem = _finite(
                    nav.get("etaSeconds"),
                    low=0.0,
                    high=MAX_NAV_ETA_SECONDS,
                )
            if rem is not None:
                return rem, "navigation"

        rows = [s for s in self._samples if now_mono - s[0] <= CLOSING_WINDOW_SECONDS]
        if len(rows) < 3:
            return None, None
        span = rows[-1][0] - rows[0][0]
        if span < CLOSING_MIN_SPAN_SECONDS:
            return None, None
        if any(
            after[1] > before[1] + CLOSING_BACKTRACK_TOLERANCE_M
            for before, after in zip(rows, rows[1:], strict=False)
        ):
            return None, None
        speed = (rows[0][1] - rows[-1][1]) / span
        if speed < CLOSING_MIN_SPEED_MPS:
            return None, None
        return (gap_m * ROAD_DISTANCE_FACTOR) / speed, "gps_trend"

    def update(
        self,
        now_mono: float,
        *,
        vehicle_state: str,
        navigation_status: dict[str, Any] | None,
        home_center: tuple[float, float] | None,
        home_radius: float = MIN_HOME_RADIUS_M,
        lead_seconds: float = 300.0,
    ) -> JourneySnapshot:
        """Update journey state from latest vehicle state and navigation payload."""
        if home_center is None:
            return self.reset_offline()

        nav = navigation_status if isinstance(navigation_status, dict) else {}
        loc_obj = nav.get("location")
        loc_coords = _coords(loc_obj)
        driving = vehicle_state == STATE_DRIVING
        is_live = not (isinstance(loc_obj, dict) and loc_obj.get("lastKnown") is True)

        reach_m = max(MIN_HOME_RADIUS_M, float(home_radius))
        edge_m = reach_m + LEAVE_MARGIN_M

        gap_m = (
            haversine_meters(loc_coords, home_center)
            if loc_coords is not None
            else None
        )
        if gap_m is not None:
            self.distance_to_home_m = gap_m

        fresh_position = is_live or not driving
        if gap_m is not None and fresh_position:
            if gap_m <= reach_m:
                self.away = False
                self.arriving = False
                self.eta_seconds = None
                self.eta_source = None
                self._samples.clear()
                self._announced_at = None
                return self.snapshot()
            if gap_m > edge_m:
                self.away = True

        if not driving or self.away is not True or gap_m is None or not is_live:
            self.eta_seconds = None
            self.eta_source = None
            self.arriving = False
            self._announced_at = None
            if not driving:
                self._samples.clear()
            return self.snapshot()

        self._samples = [
            s for s in self._samples if now_mono - s[0] <= CLOSING_WINDOW_SECONDS
        ]
        self._samples.append((now_mono, gap_m))

        eta, source = self._estimate_eta(
            now_mono,
            nav=nav,
            home_center=home_center,
            edge_m=edge_m,
            gap_m=gap_m,
        )
        self.eta_seconds = eta
        self.eta_source = source

        if self.arriving:
            if (
                (self._announced_at is not None and now_mono - self._announced_at > ARRIVING_RESET_SECONDS)
                or gap_m > 2.0 * self._announced_distance_m + 1000.0
            ):
                self.arriving = False
                self._announced_at = None
        elif eta is not None and eta <= max(60.0, float(lead_seconds)):
            self.arriving = True
            self._announced_at = now_mono
            self._announced_distance_m = gap_m

        return self.snapshot()


class HealthMonitor:
    """Hysteresis + hold-timer monitor for thermal, parked 12V, and storage health."""

    _HOLDS: dict[str, float] = {
        "overheating": HOT_HOLD_SECONDS,
        "low_battery": BATTERY_HOLD_SECONDS,
        "low_storage": STORAGE_HOLD_SECONDS,
    }

    def __init__(self) -> None:
        self.active: set[str] = set()
        self._since: dict[str, float] = {}

    def reset_offline(self) -> tuple[str, ...]:
        """Clear transient timers and active alerts when device goes offline."""
        self.active.clear()
        self._since.clear()
        return ()

    @staticmethod
    def _extract_max_temp(system_summary: dict[str, Any]) -> float | None:
        vitals = system_summary.get("vitals")
        if not isinstance(vitals, dict):
            return None
        temps = [
            val
            for key in ("cpuTempC", "gpuTempC", "hotspotTempC")
            if (val := _finite(vitals.get(key), low=0.0, high=150.0)) is not None
        ]
        return max(temps) if temps else None

    @staticmethod
    def _extract_free_gib(system_summary: dict[str, Any]) -> float | None:
        storage = system_summary.get("storage")
        if not isinstance(storage, dict):
            return None
        free_gib = _finite(storage.get("freeGiB"), low=0.0)
        if free_gib is not None:
            return free_gib
        total_gib = _finite(storage.get("totalGiB"), low=0.0)
        used_gib = _finite(storage.get("usedGiB"), low=0.0)
        if total_gib is not None and used_gib is not None:
            return max(0.0, total_gib - used_gib)
        return None

    def update(
        self,
        now_mono: float,
        *,
        vehicle_state: str,
        system_summary: dict[str, Any] | None,
        low_voltage_threshold: float,
    ) -> tuple[str, ...]:
        """Evaluate sustained health conditions and return sorted active alert keys."""
        summary = system_summary if isinstance(system_summary, dict) else {}

        temp = self._extract_max_temp(summary)
        hot_bad: bool | None = (
            None
            if temp is None
            else True
            if temp >= HOT_TEMP_C
            else False
            if temp <= COOL_TEMP_C
            else None
        )

        voltage = _finite(summary.get("batteryVoltage"), low=0.1, high=60.0)
        if vehicle_state == STATE_DRIVING:
            battery_bad: bool | None = False
        elif (
            vehicle_state != STATE_PARKED
            or voltage is None
            or voltage <= MIN_12V_BUS_VOLTAGE
        ):
            battery_bad = None
        elif voltage < low_voltage_threshold:
            battery_bad = True
        elif voltage >= low_voltage_threshold + BATTERY_RECOVERY_VOLTS:
            battery_bad = False
        else:
            battery_bad = None

        free_gib = self._extract_free_gib(summary)
        storage_bad: bool | None = (
            None
            if free_gib is None
            else True
            if free_gib < LOW_STORAGE_GIB
            else False
            if free_gib >= OK_STORAGE_GIB
            else None
        )

        readings: dict[str, bool | None] = {
            "overheating": hot_bad,
            "low_battery": battery_bad,
            "low_storage": storage_bad,
        }

        for name, bad in readings.items():
            if bad is True:
                since = self._since.setdefault(name, now_mono)
                if name not in self.active and (now_mono - since) >= self._HOLDS[name]:
                    self.active.add(name)
            elif bad is False:
                self._since.pop(name, None)
                self.active.discard(name)
            elif name not in self.active:
                self._since.pop(name, None)

        return tuple(sorted(self.active))


def build_drive_event_payload(
    drive_stats: dict[str, Any] | None,
) -> tuple[str, dict[str, Any]] | None:
    """Extract (route_id, event_attributes) from settled drive_stats.lastDrive."""
    if not isinstance(drive_stats, dict):
        return None
    last_drive = drive_stats.get("lastDrive")
    if not isinstance(last_drive, dict):
        return None
    route_id = last_drive.get("routeId")
    if not isinstance(route_id, str) or not route_id.strip():
        return None

    dist_m = _finite(last_drive.get("distanceMeters"), low=0.0)
    dur_s = _finite(last_drive.get("durationSeconds"), low=0.0)
    eng_s = _finite(last_drive.get("engagedSeconds"), low=0.0)
    aol_pct = _finite(last_drive.get("aolPercent"), low=0.0, high=100.0)
    distracted = _finite(last_drive.get("distractedMoments"), low=0.0)
    unresponsive = _finite(last_drive.get("unresponsiveMoments"), low=0.0)

    engaged_pct: float | None = None
    if dur_s is not None and dur_s > 0 and eng_s is not None:
        engaged_pct = round(min(100.0, 100.0 * eng_s / dur_s), 1)

    payload: dict[str, Any] = {}
    if dist_m is not None:
        payload["distance_km"] = round(dist_m / 1000.0, 2)
    if dur_s is not None:
        payload["duration_minutes"] = round(dur_s / 60.0, 1)
    if engaged_pct is not None:
        payload["engaged_percent"] = engaged_pct
    if aol_pct is not None:
        payload["aol_percent"] = round(aol_pct, 1)
    if distracted is not None:
        payload["distracted_moments"] = int(round(distracted))
    if unresponsive is not None:
        payload["unresponsive_moments"] = int(round(unresponsive))
    model_name = last_drive.get("modelName")
    if isinstance(model_name, str) and model_name.strip():
        payload["model"] = model_name.strip()[:80]
    return route_id.strip(), payload
