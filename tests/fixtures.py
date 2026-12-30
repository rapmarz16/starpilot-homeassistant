"""Realistic StarPilot Galaxy API response fixtures modeled on StarPilotHQ/StarPilot."""

from __future__ import annotations

from typing import Any

VALID_SLUG = "AbCdEfGh12345678"
FIRESTAR_URL = f"https://galaxy.firestar.link/{VALID_SLUG}"

DEVICE_NAME_RESPONSE: dict[str, Any] = {"name": "My Civic"}

GALAXY_STATUS_RESPONSE: dict[str, Any] = {
    "paired": True,
    "url": FIRESTAR_URL,
    "tunnelClientAvailable": True,
    "legacyPassword": False,
    "legacyPairingAvailable": False,
}

DEVICE_STATE_DRIVING: dict[str, Any] = {"state": "driving", "maxAgeMs": 2850}
DEVICE_STATE_PARKED: dict[str, Any] = {"state": "parked", "maxAgeMs": 3000}
DEVICE_STATE_STANDBY: dict[str, Any] = {"state": "standby", "maxAgeMs": 2900}

SYSTEM_SUMMARY_NORMAL: dict[str, Any] = {
    "schemaVersion": 1,
    "mode": "local-runtime",
    "source": "Local Linux system telemetry",
    "deviceType": "tici",
    "sampledAt": 1735500000.0,
    "cpuPercent": 42.5,
    "cores": [{"name": "cpu0", "percent": 40.0}],
    "memory": {
        "totalMiB": 3800.0,
        "usedMiB": 1900.0,
        "availableMiB": 1900.0,
        "percent": 50.0,
    },
    "batteryVoltage": 12.65,
    "storage": {"usedGiB": 48.0, "totalGiB": 120.0, "freeGiB": 72.0},
    "recordingStorage": {"usedGiB": 250.0, "totalGiB": 500.0, "freeGiB": 250.0},
    "uptimeSeconds": 14400.0,
    "processCount": 120,
    "processes": [],
    "vitals": {
        "cpuTempC": 58.2,
        "gpuTempC": 54.1,
        "hotspotTempC": 61.5,
        "onboardMaxAgeMs": 4500,
    },
}

SYSTEM_SUMMARY_LOW_BATTERY: dict[str, Any] = {
    **SYSTEM_SUMMARY_NORMAL,
    "batteryVoltage": 11.75,
}

DRIVE_STATS_RESPONSE: dict[str, Any] = {
    "schemaVersion": 1,
    "isMetric": True,
    "analysis": {
        "running": False,
        "pending": 0,
        "state": "ready",
        "failed": 0,
        "quarantined": 0,
        "failures": [],
        "scanIncomplete": False,
    },
    "totals": {
        "distanceMeters": 1254320.0,
        "durationSeconds": 54000.0,
        "engagedSeconds": 45900.0,
        "drives": 62,
        "aolSeconds": 51300.0,
        "aolPercent": 95.0,
        "aolDurationSeconds": 54000.0,
        "aolDrives": 62,
    },
    "pastWeek": {
        "distanceMeters": 182500.0,
        "durationSeconds": 7200.0,
        "engagedSeconds": 6120.0,
        "drives": 8,
    },
    "week": {
        "days": [
            {"date": "2026-12-28", "distanceMeters": 45000.0},
            {"date": "2026-12-29", "distanceMeters": 32400.0},
        ],
        "distanceMeters": 77400.0,
        "durationSeconds": 3600.0,
        "engagedPercent": 86.5,
        "drives": 4,
        "timezone": "America/New_York",
        "aolSeconds": 3456.0,
        "aolPercent": 96.0,
        "aolDurationSeconds": 3600.0,
        "aolDrives": 4,
    },
    "lastDrive": {
        "routeId": "00000042--a1b2c3d4e5",
        "complete": True,
        "ignored": False,
        "partial": False,
        "segmentCount": 18,
        "startTime": 1735490000.0,
        "endTime": 1735491200.0,
        "distanceMeters": 24800.0,
        "durationSeconds": 1200.0,
        "engagedSeconds": 1056.0,
        "engagedPercent": 88.0,
        "aolSeconds": 1164.0,
        "aolPercent": 97.0,
        "distractedMoments": 1,
        "unresponsiveMoments": 0,
        "model": "StarModel v3",
    },
    "recentDrives": [],
    "records": [{"kind": "longestDrive", "value": 120000.0}],
    "models": [
        {"name": "StarModel v3", "distanceMeters": 900000.0, "durationSeconds": 38000.0, "drives": 45}
    ],
    "coverage": {
        "scope": "analyzedLocalRoutes",
        "timezone": "America/New_York",
        "cachedRoutes": 62,
        "completeRoutes": 62,
    },
}

SOFTWARE_STATUS_RESPONSE: dict[str, Any] = {
    "schemaVersion": 1,
    "installed": {
        "version": "0.10.2",
        "displayVersion": "StarPilot 2026.12",
        "branch": "release",
        "commit": "abcdef1234567890abcdef1234567890abcdef12",
    },
    "updater": {
        "state": "idle",
        "targetBranch": "release",
        "lastCheckedAt": 1735499000.0,
        "lastSuccessAt": 1735400000.0,
        "lastFetchAt": 1735499000.0,
        "targetChangeFound": True,
        "finalizedUpdateReady": True,
        "osUpdate": {"required": True, "branch": "agnos-13"},
        "failedCount": 0,
        "fast": None,
    },
}

MODEL_STATUS_RESPONSE: dict[str, Any] = {
    "schemaVersion": 1,
    "catalog": [
        {"id": "star-v3", "name": "StarModel v3", "selectable": True},
        {"id": "star-v2", "name": "StarModel v2", "selectable": True},
    ],
    "requestedId": "star-v3",
    "loadedId": "star-v3",
    "variant": "standard",
    "health": "ready",
    "fallbackReason": None,
    "artifactSha256": "deadbeef",
    "pendingNextStart": False,
}

MAP_STATUS_RESPONSE: dict[str, Any] = {
    "schemaVersion": 1,
    "qualification": "unqualified",
    "state": "ready",
    "candidateSpeedMps": 20.1,
    "roadStatus": "matched",
    "gpsSource": "ublox",
    "gpsAgeMs": 120,
    "tileLoaded": True,
}

NAVIGATION_STATUS_RESPONSE: dict[str, Any] = {
    "enabled": True,
    "revision": "rev-42",
    "status": "guiding",
    "activeRouteSource": "comma",
    "turnSlowdownPercent": 15,
    "destination": {
        "id": "dest-1",
        "name": "Office",
        "latitude": 37.7749,
        "longitude": -122.4194,
        "address": "123 Market St, San Francisco, CA",
    },
    "location": {
        "latitude": 37.7812,
        "longitude": -122.4055,
        "accuracy": 6,
        "bearing": 142.3,
        "source": "ublox",
    },
    "instruction": {"maneuver": "turn_right", "distanceMeters": 350},
}

SENTRY_EVENTS_RESPONSE: dict[str, Any] = {
    "schemaVersion": 1,
    "source": "local",
    "scanIncomplete": False,
    "capacity": 512,
    "storageBytes": 12_500_000,
    "storageIncomplete": False,
    "events": [
        {
            "eventId": "0123456789abcdef0123456789abcdef",
            "kind": "warning",
            "systemTimeMs": 1735495000000,
            "images": ["wide"],
        },
        {
            "eventId": "fedcba9876543210fedcba9876543210",
            "kind": "alarm",
            "systemTimeMs": 1735499900000,
            "images": ["wide", "cabin"],
        },
    ],
}

SENTRY_NOTIFICATIONS_RESPONSE: dict[str, Any] = {
    "alerts": {"motion": True, "battery": False},
    "subscriptionCount": 1,
    "appPushAvailable": True,
}

CRASH_REPORTS_RESPONSE: dict[str, Any] = {
    "schemaVersion": 1,
    "reports": [
        {"id": "tok1", "name": "crash-2026-12-28.log", "size": 4096, "modifiedAt": 1735400000.0}
    ],
    "scanIncomplete": False,
    "listLimited": False,
    "reportCount": 1,
    "storageBytes": 4096,
    "storageIncomplete": False,
}
