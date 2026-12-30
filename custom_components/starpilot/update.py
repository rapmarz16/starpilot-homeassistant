"""Update platform for StarPilot software and AGNOS OS updates."""

from __future__ import annotations

from typing import Any

from homeassistant.components.update import UpdateEntity, UpdateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import StarPilotConfigEntry
from .api import StarPilotError
from .coordinator import StarPilotDataUpdateCoordinator
from .entity import StarPilotEntity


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
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS
    )

    def __init__(self, coordinator: StarPilotDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "update_software")

    @property
    def installed_version(self) -> str | None:
        """Return currently installed StarPilot version + short commit."""
        data = self.coordinator.data
        if data is None:
            return None
        installed = data.software_status.get("installed", {})
        version = installed.get("displayVersion") or installed.get("version")
        commit = installed.get("commit")
        if version and isinstance(commit, str) and commit:
            return f"{version} ({commit[:7]})"
        return version or (commit[:7] if isinstance(commit, str) and commit else None)

    @property
    def latest_version(self) -> str | None:
        """Return latest available version label when an update is available."""
        data = self.coordinator.data
        if data is None:
            return None
        updater = data.software_status.get("updater", {})
        installed = self.installed_version
        has_update = bool(
            updater.get("finalizedUpdateReady") or updater.get("targetChangeFound")
        )
        if not has_update:
            return installed
        target = updater.get("targetBranch") or "update"
        return f"Update available ({target})"

    @property
    def in_progress(self) -> bool | int:
        """Return progress percentage or active boolean when updater is working."""
        data = self.coordinator.data
        if data is None:
            return False
        fast = data.software_status.get("updater", {}).get("fast")
        if isinstance(fast, dict):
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
        updater = data.software_status.get("updater", {})
        installed = data.software_status.get("installed", {})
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
        updater = data.software_status.get("updater", {}) if data else {}
        installed = data.software_status.get("installed", {}) if data else {}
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
        await self.coordinator.async_request_full_refresh()


class StarPilotAgnosUpdateEntity(StarPilotEntity, UpdateEntity):
    """Informational HA Update entity for AGNOS OS updates."""

    _attr_translation_key = "agnos_os"
    _attr_title = "AGNOS OS"

    def __init__(self, coordinator: StarPilotDataUpdateCoordinator) -> None:
        super().__init__(coordinator, "update_agnos")

    @property
    def installed_version(self) -> str | None:
        """Return installed AGNOS label."""
        data = self.coordinator.data
        if data is None or not data.software_status:
            return None
        return "Current"

    @property
    def latest_version(self) -> str | None:
        """Return pending AGNOS branch when an OS update is required."""
        data = self.coordinator.data
        if data is None or not data.software_status:
            return None
        os_update = data.software_status.get("updater", {}).get("osUpdate", {})
        if isinstance(os_update, dict) and os_update.get("required"):
            branch = os_update.get("branch") or "new release"
            return f"AGNOS update ({branch})"
        return "Current"
