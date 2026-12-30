"""Update platform for StarPilot software and AGNOS OS updates."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .const import STATE_PARKED
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


def _subdict(parent: Any, key: str) -> dict[str, Any]:
    if isinstance(parent, dict):
        val = parent.get(key)
        if isinstance(val, dict):
            return val
    return {}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: StarPilotConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up StarPilot update entities."""
    coordinator = entry.runtime_data
    async_add_entities(
        [
            StarPilotSoftwareUpdateEntity(coordinator),
            StarPilotAgnosUpdateEntity(coordinator),
        ]
    )


class StarPilotSoftwareUpdateEntity(StarPilotEntity, UpdateEntity):
    """Native HA Update entity for StarPilot software."""

    _attr_translation_key = "starpilot_software"
    _attr_title = "StarPilot"

    def __init__(self, coordinator: StarPilotDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "update_software")

    @property
    def supported_features(self) -> UpdateEntityFeature:
        """Offer INSTALL only when StarPilot has finalized an update ready to install."""
        features = UpdateEntityFeature.PROGRESS
        data = self.coordinator.data
        updater = _subdict(data.software_status if data else None, "updater")
        if updater.get("finalizedUpdateReady"):
            features |= UpdateEntityFeature.INSTALL
        return features

    @property
    def installed_version(self) -> str | None:
        """Return currently installed StarPilot version + short commit."""
        data = self.coordinator.data
        if data is None:
            return None
        installed = _subdict(data.software_status, "installed")
        version = installed.get("displayVersion") or installed.get("version")
        commit = installed.get("commit")
        if version and isinstance(commit, str) and commit:
            return f"{version} ({commit[:7]})"
        return version or (commit[:7] if isinstance(commit, str) and commit else None)

    @property
    def latest_version(self) -> str | None:
        """Return a version token tied to fetch time/branch so skipping doesn't hide later updates."""
        data = self.coordinator.data
        if data is None:
            return None
        updater = _subdict(data.software_status, "updater")
        installed = self.installed_version
        ready = bool(updater.get("finalizedUpdateReady"))
        found = bool(updater.get("targetChangeFound"))
        if not (ready or found):
            return installed

        target = updater.get("targetBranch") or "update"
        fetch_ts = updater.get("lastFetchAt") or updater.get("lastCheckedAt")
        stamp = ""
        if isinstance(fetch_ts, (int, float)) and fetch_ts > 0:
            stamp = f" @{datetime.fromtimestamp(fetch_ts, timezone.utc).strftime('%Y-%m-%d %H:%M')}"
        status_label = "Ready" if ready else "Available"
        return f"{status_label} ({target}{stamp})"

    @property
    def in_progress(self) -> bool | int:
        """Return progress percentage or active boolean when updater is working."""
        data = self.coordinator.data
        if data is None:
            return False
        fast = _subdict(_subdict(data.software_status, "updater"), "fast")
        if fast:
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
                    return int(max(0, min(100, pct)))
                return True
        return False

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Expose updater diagnostics."""
        data = self.coordinator.data
        if data is None or not data.software_status:
            return {}
        updater = _subdict(data.software_status, "updater")
        installed = _subdict(data.software_status, "installed")
        return {
            "branch": installed.get("branch"),
            "target_branch": updater.get("targetBranch"),
            "updater_state": updater.get("state"),
            "finalized_update_ready": updater.get("finalizedUpdateReady"),
            "target_change_found": updater.get("targetChangeFound"),
            "failed_count": updater.get("failedCount"),
        }

    async def async_install(
        self, version: str | None, backup: bool, **kwargs: Any
    ) -> None:
        """Trigger a parked StarPilot software update via Galaxy."""
        data = self.coordinator.data
        if data is None or not data.online:
            raise HomeAssistantError("StarPilot device is offline")
        if data.vehicle_state != STATE_PARKED:
            raise HomeAssistantError(
                f"StarPilot updates require the vehicle to be parked (currently {data.vehicle_state})"
            )
        updater = _subdict(data.software_status, "updater")
        if not updater.get("finalizedUpdateReady"):
            raise HomeAssistantError(
                "Update is not finalized for install yet; wait for download or press Check for updates"
            )
        installed = _subdict(data.software_status, "installed")
        branch = updater.get("targetBranch") or installed.get("branch")
        if not branch:
            raise HomeAssistantError(
                "Target branch unknown; refresh while device is online first"
            )
        try:
            await self.coordinator.client.async_software_action(
                "install", branch=str(branch)
            )
        except StarPilotError as err:
            raise HomeAssistantError(f"Failed to start StarPilot update: {err}") from err
        await self.coordinator.async_refresh_software()


class StarPilotAgnosUpdateEntity(StarPilotEntity, UpdateEntity):
    """Informational HA Update entity for AGNOS OS updates."""

    _attr_translation_key = "agnos_os"
    _attr_title = "AGNOS OS"

    def __init__(self, coordinator: StarPilotDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "update_agnos")

    @property
    def installed_version(self) -> str | None:
        data = self.coordinator.data
        if data is None or not data.software_status:
            return None
        return "Current"

    @property
    def latest_version(self) -> str | None:
        data = self.coordinator.data
        if data is None or not data.software_status:
            return None
        os_update = _subdict(_subdict(data.software_status, "updater"), "osUpdate")
        if os_update.get("required"):
            branch = os_update.get("branch") or "new release"
            return f"AGNOS update ({branch})"
        return "Current"
