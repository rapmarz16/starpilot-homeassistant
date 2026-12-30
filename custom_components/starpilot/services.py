"""Home Assistant services for safe StarPilot automations."""

from __future__ import annotations

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, device_registry as dr

from .api import StarPilotError
from .const import (
    ATTR_ADDRESS,
    ATTR_CAMERA,
    ATTR_DEVICE_ID,
    ATTR_LATITUDE,
    ATTR_LONGITUDE,
    ATTR_NAME,
    ATTR_QUERY,
    ATTR_ZONE,
    CAMERAS,
    DOMAIN,
    SERVICE_CAPTURE_SNAPSHOT,
    SERVICE_CHECK_UPDATES,
    SERVICE_CLEAR_DESTINATION,
    SERVICE_REBUILD_DASHBOARD,
    SERVICE_REFRESH,
    SERVICE_SEND_DESTINATION,
)
from .coordinator import StarPilotDataUpdateCoordinator
from .frontend import async_rebuild_dashboard
from .geocoding import (
    async_resolve_destination_query,
    resolve_zone_destination,
)

SEND_DESTINATION_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_ZONE): cv.string,
        vol.Optional(ATTR_QUERY): cv.string,
        vol.Optional(ATTR_NAME): cv.string,
        vol.Optional(ATTR_LATITUDE): vol.All(
            vol.Coerce(float), vol.Range(min=-90.0, max=90.0)
        ),
        vol.Optional(ATTR_LONGITUDE): vol.All(
            vol.Coerce(float), vol.Range(min=-180.0, max=180.0)
        ),
        vol.Optional(ATTR_ADDRESS): cv.string,
    }
)

CAPTURE_SNAPSHOT_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): cv.string,
        vol.Optional(ATTR_CAMERA, default="wide"): vol.In(CAMERAS),
    }
)

TARGET_DEVICE_SCHEMA = vol.Schema(
    {
        vol.Optional(ATTR_DEVICE_ID): cv.string,
    }
)


def _resolve_coordinators(
    hass: HomeAssistant, device_id: str | None
) -> list[StarPilotDataUpdateCoordinator]:
    """Resolve target StarPilot coordinator; require device_id when >1 car is configured."""
    coordinators: dict[str, StarPilotDataUpdateCoordinator] = hass.data.get(DOMAIN, {})
    if not coordinators:
        raise ServiceValidationError("No StarPilot devices are configured")

    if not device_id:
        if len(coordinators) > 1:
            raise ServiceValidationError(
                "Multiple StarPilot devices are configured; specify device_id"
            )
        return list(coordinators.values())

    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get(device_id)
    if device is None:
        raise ServiceValidationError(f"Unknown StarPilot device_id: {device_id}")

    matched = [
        coordinators[entry_id]
        for entry_id in device.config_entries
        if entry_id in coordinators
    ]
    if not matched:
        raise ServiceValidationError(
            f"Device {device_id} is not associated with an active StarPilot entry"
        )
    return matched


def async_register_services(hass: HomeAssistant) -> None:
    """Register StarPilot services once across all config entries."""
    if hass.services.has_service(DOMAIN, SERVICE_SEND_DESTINATION):
        return

    async def handle_send_destination(call: ServiceCall) -> None:
        coordinators = _resolve_coordinators(hass, call.data.get(ATTR_DEVICE_ID))
        zone_id = call.data.get(ATTR_ZONE)
        query = call.data.get(ATTR_QUERY)
        name = call.data.get(ATTR_NAME)
        latitude = call.data.get(ATTR_LATITUDE)
        longitude = call.data.get(ATTR_LONGITUDE)
        address = call.data.get(ATTR_ADDRESS)

        if zone_id:
            try:
                resolved = resolve_zone_destination(
                    hass, zone_id, name_override=name
                )
            except HomeAssistantError as err:
                raise ServiceValidationError(str(err)) from err
            name = resolved.name
            latitude = resolved.latitude
            longitude = resolved.longitude
        elif query:
            resolved = await async_resolve_destination_query(
                hass,
                query,
                coordinator=coordinators[0],
                name_override=name,
            )
            name = resolved.name
            latitude = resolved.latitude
            longitude = resolved.longitude
            if not address:
                address = resolved.address
        elif not name or latitude is None or longitude is None:
            raise ServiceValidationError(
                "Specify a zone, a search query, or name, latitude, and longitude"
            )

        for coordinator in coordinators:
            try:
                await coordinator.client.async_set_navigation_destination(
                    name=name,
                    latitude=latitude,
                    longitude=longitude,
                    address=address,
                )
            except StarPilotError as err:
                raise HomeAssistantError(
                    f"Failed to send destination to {coordinator.data.device_name}: {err}"
                ) from err
            await coordinator.async_refresh_navigation()

    async def handle_clear_destination(call: ServiceCall) -> None:
        coordinators = _resolve_coordinators(hass, call.data.get(ATTR_DEVICE_ID))
        for coordinator in coordinators:
            try:
                await coordinator.client.async_clear_navigation_destination()
            except StarPilotError as err:
                raise HomeAssistantError(
                    f"Failed to clear destination on {coordinator.data.device_name}: {err}"
                ) from err
            await coordinator.async_refresh_navigation()

    async def handle_check_updates(call: ServiceCall) -> None:
        coordinators = _resolve_coordinators(hass, call.data.get(ATTR_DEVICE_ID))
        for coordinator in coordinators:
            try:
                await coordinator.client.async_software_action("check")
            except StarPilotError as err:
                raise HomeAssistantError(
                    f"Failed to check updates on {coordinator.data.device_name}: {err}"
                ) from err
            await coordinator.async_refresh_software()
            coordinator.schedule_software_followup_refreshes()

    async def handle_refresh(call: ServiceCall) -> None:
        coordinators = _resolve_coordinators(hass, call.data.get(ATTR_DEVICE_ID))
        for coordinator in coordinators:
            await coordinator.async_request_full_refresh()

    async def handle_capture_snapshot(call: ServiceCall) -> None:
        coordinators = _resolve_coordinators(hass, call.data.get(ATTR_DEVICE_ID))
        camera_id = call.data[ATTR_CAMERA]
        for coordinator in coordinators:
            cameras = getattr(coordinator, "cameras", {})
            cam = cameras.get(camera_id)
            if cam is None:
                raise HomeAssistantError(f"Camera '{camera_id}' is not initialized")
            await cam.async_capture_snapshot(force=False)

    async def handle_rebuild_dashboard(_call: ServiceCall) -> None:
        if not hass.data.get(DOMAIN):
            raise ServiceValidationError("No StarPilot devices are configured")
        await async_rebuild_dashboard(hass)

    hass.services.async_register(
        DOMAIN,
        SERVICE_SEND_DESTINATION,
        handle_send_destination,
        schema=SEND_DESTINATION_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CLEAR_DESTINATION,
        handle_clear_destination,
        schema=TARGET_DEVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CHECK_UPDATES,
        handle_check_updates,
        schema=TARGET_DEVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REFRESH,
        handle_refresh,
        schema=TARGET_DEVICE_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_CAPTURE_SNAPSHOT,
        handle_capture_snapshot,
        schema=CAPTURE_SNAPSHOT_SCHEMA,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_REBUILD_DASHBOARD,
        handle_rebuild_dashboard,
        schema=vol.Schema({}),
    )


def async_unregister_services(hass: HomeAssistant) -> None:
    """Remove StarPilot services when the last config entry is unloaded."""
    for service_name in (
        SERVICE_SEND_DESTINATION,
        SERVICE_CLEAR_DESTINATION,
        SERVICE_CHECK_UPDATES,
        SERVICE_REFRESH,
        SERVICE_CAPTURE_SNAPSHOT,
        SERVICE_REBUILD_DASHBOARD,
    ):
        if hass.services.has_service(DOMAIN, service_name):
            hass.services.async_remove(DOMAIN, service_name)
