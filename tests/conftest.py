"""Pytest configuration with lightweight Home Assistant shims for standalone execution."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import timedelta
from enum import IntFlag, StrEnum
import sys
import types
from typing import Any, Generic, TypeVar

_T = TypeVar("_T")


def _install_ha_shims() -> None:
    """Install minimal Home Assistant module shims when HA core is not installed."""
    try:
        import homeassistant  # noqa: F401
        return
    except ImportError:
        pass

    def _make_mod(name: str) -> types.ModuleType:
        mod = types.ModuleType(name)
        sys.modules[name] = mod
        if "." in name:
            parent_name, attr = name.rsplit(".", 1)
            if parent_name in sys.modules:
                setattr(sys.modules[parent_name], attr, mod)
        return mod

    _make_mod("homeassistant")
    core_mod = _make_mod("homeassistant.core")
    const_mod = _make_mod("homeassistant.const")
    exc_mod = _make_mod("homeassistant.exceptions")
    ce_mod = _make_mod("homeassistant.config_entries")
    _make_mod("homeassistant.helpers")
    aiohttp_mod = _make_mod("homeassistant.helpers.aiohttp_client")
    cv_mod = _make_mod("homeassistant.helpers.config_validation")
    dr_mod = _make_mod("homeassistant.helpers.device_registry")
    er_mod = _make_mod("homeassistant.helpers.entity_registry")
    ep_mod = _make_mod("homeassistant.helpers.entity_platform")
    rs_mod = _make_mod("homeassistant.helpers.restore_state")
    sel_mod = _make_mod("homeassistant.helpers.selector")
    svc_mod = _make_mod("homeassistant.helpers.service")
    uc_mod = _make_mod("homeassistant.helpers.update_coordinator")

    _make_mod("homeassistant.components")
    fe_mod = _make_mod("homeassistant.components.frontend")
    http_mod = _make_mod("homeassistant.components.http")
    bin_mod = _make_mod("homeassistant.components.binary_sensor")
    btn_mod = _make_mod("homeassistant.components.button")
    cam_mod = _make_mod("homeassistant.components.camera")
    dt_mod = _make_mod("homeassistant.components.device_tracker")
    ev_mod = _make_mod("homeassistant.components.event")
    img_mod = _make_mod("homeassistant.components.image")
    sen_mod = _make_mod("homeassistant.components.sensor")
    sw_mod = _make_mod("homeassistant.components.switch")
    txt_mod = _make_mod("homeassistant.components.text")
    upd_mod = _make_mod("homeassistant.components.update")

    class HomeAssistantError(Exception):
        pass

    class ServiceValidationError(HomeAssistantError):
        pass

    class ConfigEntryAuthFailed(HomeAssistantError):
        pass

    exc_mod.HomeAssistantError = HomeAssistantError
    exc_mod.ServiceValidationError = ServiceValidationError
    exc_mod.ConfigEntryAuthFailed = ConfigEntryAuthFailed

    class EntityCategory(StrEnum):
        CONFIG = "config"
        DIAGNOSTIC = "diagnostic"

    class UnitOfElectricPotential(StrEnum):
        VOLT = "V"

    class UnitOfLength(StrEnum):
        KILOMETERS = "km"

    class UnitOfTemperature(StrEnum):
        CELSIUS = "°C"

    class UnitOfTime(StrEnum):
        MINUTES = "min"

    const_mod.EntityCategory = EntityCategory
    const_mod.PERCENTAGE = "%"
    const_mod.EVENT_THEMES_UPDATED = "themes_updated"
    const_mod.EVENT_LOVELACE_UPDATED = "lovelace_updated"
    const_mod.EVENT_HOMEASSISTANT_STOP = "homeassistant_stop"
    const_mod.EVENT_HOMEASSISTANT_STARTED = "homeassistant_started"
    const_mod.UnitOfElectricPotential = UnitOfElectricPotential
    const_mod.UnitOfLength = UnitOfLength
    const_mod.UnitOfTemperature = UnitOfTemperature
    const_mod.UnitOfTime = UnitOfTime

    class ServiceCall:
        def __init__(self, domain: str, service: str, data: dict[str, Any]) -> None:
            self.domain = domain
            self.service = service
            self.data = data

    class ServiceRegistry:
        def __init__(self) -> None:
            self._services: dict[tuple[str, str], tuple[Callable[..., Any], Any]] = {}
            self.admin_services: set[tuple[str, str]] = set()

        def has_service(self, domain: str, service: str) -> bool:
            return (domain, service) in self._services

        def async_register(
            self,
            domain: str,
            service: str,
            handler: Callable[..., Any],
            schema: Any = None,
        ) -> None:
            self._services[(domain, service)] = (handler, schema)

        def async_remove(self, domain: str, service: str) -> None:
            self._services.pop((domain, service), None)
            self.admin_services.discard((domain, service))

        async def async_call(
            self, domain: str, service: str, service_data: dict[str, Any] | None = None
        ) -> None:
            handler, schema = self._services[(domain, service)]
            data = dict(service_data or {})
            if schema is not None:
                data = schema(data)
            await handler(ServiceCall(domain, service, data))

    def _async_register_admin_service(
        hass: Any,
        domain: str,
        service: str,
        handler: Callable[..., Any],
        schema: Any = None,
    ) -> None:
        hass.services.async_register(domain, service, handler, schema=schema)
        hass.services.admin_services.add((domain, service))

    svc_mod.async_register_admin_service = _async_register_admin_service

    class ConfigEntriesManager:
        def __init__(self) -> None:
            self._entries: dict[str, Any] = {}
            self.reloaded: list[str] = []

        def add(self, entry: Any) -> None:
            self._entries[entry.entry_id] = entry

        def async_get_entry(self, entry_id: str) -> Any | None:
            return self._entries.get(entry_id)

        def async_entries(self, domain: str | None = None) -> list[Any]:
            return list(self._entries.values())

        async def async_forward_entry_setups(
            self, entry: Any, platforms: tuple[str, ...]
        ) -> None:
            return None

        async def async_unload_platforms(
            self, entry: Any, platforms: tuple[str, ...]
        ) -> bool:
            return True

        async def async_reload(self, entry_id: str) -> None:
            self.reloaded.append(entry_id)

    class Event:
        def __init__(self, event_type: str, data: dict[str, Any] | None = None) -> None:
            self.event_type = event_type
            self.data = dict(data or {})

    class EventBus:
        def __init__(self) -> None:
            self._listeners: dict[str, list[Callable[[Event], None]]] = {}
            self.fired: list[Event] = []

        def async_listen(
            self, event_type: str, listener: Callable[[Event], Any]
        ) -> Callable[[], None]:
            self._listeners.setdefault(event_type, []).append(listener)

            def _unsub() -> None:
                lst = self._listeners.get(event_type, [])
                if listener in lst:
                    lst.remove(listener)

            return _unsub

        def async_listen_once(
            self, event_type: str, listener: Callable[[Event], Any]
        ) -> Callable[[], None]:
            def _once(ev: Event) -> Any:
                _unsub()
                return listener(ev)

            _unsub = self.async_listen(event_type, _once)
            return _unsub

        def async_fire(
            self, event_type: str, event_data: dict[str, Any] | None = None
        ) -> None:
            ev = Event(event_type, event_data)
            self.fired.append(ev)
            for listener in list(self._listeners.get(event_type, [])):
                listener(ev)

    class _States:
        def __init__(self) -> None:
            self._states: dict[str, Any] = {}

        def async_set(
            self, entity_id: str, state: str, attributes: dict[str, Any] | None = None
        ) -> None:
            self._states[entity_id] = types.SimpleNamespace(
                entity_id=entity_id, state=state, attributes=dict(attributes or {})
            )

        def get(self, entity_id: str) -> Any | None:
            return self._states.get(entity_id)

    class HomeAssistant:
        def __init__(self, time_zone: str = "America/New_York") -> None:
            self.data: dict[str, Any] = {}
            self.bus = EventBus()
            self.states = _States()
            self.services = ServiceRegistry()
            self.config = types.SimpleNamespace(time_zone=time_zone)
            self.config_entries = ConfigEntriesManager()

    def callback(func: Callable[..., Any]) -> Callable[..., Any]:
        return func

    core_mod.Event = Event
    core_mod.HomeAssistant = HomeAssistant
    core_mod.ServiceCall = ServiceCall
    core_mod.callback = callback

    class ConfigEntry(Generic[_T]):
        def __init__(
            self,
            *,
            entry_id: str = "entry_1",
            unique_id: str | None = "starpilot_AbCdEfGh12345678",
            title: str = "My Civic",
            data: dict[str, Any] | None = None,
            options: dict[str, Any] | None = None,
            disabled_by: str | None = None,
        ) -> None:
            self.entry_id = entry_id
            self.unique_id = unique_id
            self.title = title
            self.data = dict(data or {})
            self.options = dict(options or {})
            self.disabled_by = disabled_by
            self.runtime_data: Any = None
            self._unload_callbacks: list[Callable[[], None]] = []
            self._update_listeners: list[Callable[..., Any]] = []

        def add_update_listener(self, listener: Callable[..., Any]) -> Callable[[], None]:
            self._update_listeners.append(listener)
            return lambda: self._update_listeners.remove(listener)

        def async_on_unload(self, func: Callable[[], None]) -> None:
            self._unload_callbacks.append(func)

        def async_create_background_task(
            self, hass: Any, coro: Any, name: str = ""
        ) -> Any:
            import asyncio

            return asyncio.create_task(coro)

    class AbortFlow(Exception):
        def __init__(self, reason: str) -> None:
            super().__init__(reason)
            self.reason = reason

    class ConfigFlow:
        def __init_subclass__(cls, domain: str | None = None, **kwargs: Any) -> None:
            super().__init_subclass__(**kwargs)
            cls.domain = domain

        hass: Any = None
        context: dict[str, Any] = {}
        _unique_id: str | None = None
        _configured_unique_ids: set[str] = set()

        async def async_set_unique_id(self, unique_id: str) -> None:
            self._unique_id = unique_id

        def _abort_if_unique_id_configured(self) -> None:
            if self._unique_id in getattr(self, "_configured_unique_ids", set()):
                raise AbortFlow("already_configured")

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
            description_placeholders: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
                "description_placeholders": description_placeholders or {},
            }

        def async_create_entry(
            self, *, title: str, data: dict[str, Any]
        ) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

        def async_abort(self, *, reason: str) -> dict[str, Any]:
            return {"type": "abort", "reason": reason}

        def async_update_reload_and_abort(
            self,
            entry: ConfigEntry[Any],
            *,
            title: str | None = None,
            data: dict[str, Any] | None = None,
        ) -> dict[str, Any]:
            if title is not None:
                entry.title = title
            if data is not None:
                entry.data = dict(data)
            return {
                "type": "abort",
                "reason": "reauth_or_reconfigure_successful",
                "data": entry.data,
            }

    class OptionsFlow:
        config_entry: Any = None

        def async_show_form(
            self,
            *,
            step_id: str,
            data_schema: Any = None,
            errors: dict[str, str] | None = None,
        ) -> dict[str, Any]:
            return {
                "type": "form",
                "step_id": step_id,
                "data_schema": data_schema,
                "errors": errors or {},
            }

        def async_create_entry(
            self, *, title: str, data: dict[str, Any]
        ) -> dict[str, Any]:
            return {"type": "create_entry", "title": title, "data": data}

    class OptionsFlowWithReload(OptionsFlow):
        pass

    ce_mod.ConfigEntry = ConfigEntry
    ce_mod.ConfigFlow = ConfigFlow
    ce_mod.ConfigFlowResult = dict[str, Any]
    ce_mod.OptionsFlow = OptionsFlow
    ce_mod.OptionsFlowWithReload = OptionsFlowWithReload
    ce_mod.AbortFlow = AbortFlow

    class _DummyAsyncSession:
        def __init__(self, cookie_jar: Any = None) -> None:
            self.cookie_jar = cookie_jar
            self.closed = False

        async def close(self) -> None:
            self.closed = True

    def _create_clientsession(hass: Any, **kwargs: Any) -> Any:
        factory = getattr(hass, "_session_factory", None)
        if callable(factory):
            return factory(**kwargs)
        return _DummyAsyncSession(cookie_jar=kwargs.get("cookie_jar"))

    aiohttp_mod.async_get_clientsession = lambda hass: getattr(hass, "_client_session", None)
    aiohttp_mod.async_create_clientsession = _create_clientsession

    cv_mod.string = lambda v: str(v)

    @dataclass
    class DeviceInfo:
        identifiers: set[tuple[str, str]] = field(default_factory=set)
        name: str | None = None
        manufacturer: str | None = None
        model: str | None = None
        sw_version: str | None = None
        configuration_url: str | None = None

    @dataclass
    class _DeviceEntry:
        id: str
        config_entry_id: str
        config_entries: set[str]
        identifiers: set[tuple[str, str]] = field(default_factory=set)

    class _DeviceRegistry:
        def __init__(self) -> None:
            self._devices: dict[str, _DeviceEntry] = {}

        def register(
            self,
            device_id: str,
            entry_id: str,
            *,
            identifiers: set[tuple[str, str]] | None = None,
        ) -> None:
            self._devices[device_id] = _DeviceEntry(
                device_id, entry_id, {entry_id}, set(identifiers or set())
            )

        def async_get(self, device_id: str) -> _DeviceEntry | None:
            return self._devices.get(device_id)

        def async_get_device(
            self, *, identifiers: set[tuple[str, str]] | None = None
        ) -> _DeviceEntry | None:
            if not identifiers:
                return None
            for dev in self._devices.values():
                if dev.identifiers & identifiers:
                    return dev
            return None

    @dataclass
    class _RegistryEntity:
        entity_id: str
        unique_id: str
        config_entry_id: str
        disabled_by: str | None = None

    class _EntityRegistry:
        def __init__(self) -> None:
            self._entries: list[_RegistryEntity] = []

        def register(
            self,
            entity_id: str,
            unique_id: str,
            config_entry_id: str,
            *,
            disabled_by: str | None = None,
        ) -> None:
            self._entries.append(
                _RegistryEntity(entity_id, unique_id, config_entry_id, disabled_by)
            )

    def _er_async_get(hass: Any) -> _EntityRegistry:
        return hass.data.setdefault("_entity_registry", _EntityRegistry())

    def _er_entries_for_config_entry(
        registry: _EntityRegistry, config_entry_id: str
    ) -> list[_RegistryEntity]:
        return [e for e in registry._entries if e.config_entry_id == config_entry_id]

    er_mod.async_get = _er_async_get
    er_mod.async_entries_for_config_entry = _er_entries_for_config_entry

    def _register_panel(
        hass: Any, component_name: str, **kwargs: Any
    ) -> None:
        panels = hass.data.setdefault("frontend_panels", {})
        panels[kwargs["frontend_url_path"]] = {"component": component_name, **kwargs}

    def _remove_panel(hass: Any, frontend_url_path: str) -> None:
        hass.data.get("frontend_panels", {}).pop(frontend_url_path, None)

    def _add_extra_js_url(hass: Any, url: str, es5: bool = False) -> None:
        hass.data.setdefault("extra_js_urls", set()).add(url)

    def _remove_extra_js_url(hass: Any, url: str, es5: bool = False) -> None:
        hass.data.setdefault("extra_js_urls", set()).discard(url)

    fe_mod.DATA_THEMES = "frontend_themes"
    fe_mod.async_register_built_in_panel = _register_panel
    fe_mod.async_remove_panel = _remove_panel
    fe_mod.add_extra_js_url = _add_extra_js_url
    fe_mod.remove_extra_js_url = _remove_extra_js_url

    @dataclass
    class StaticPathConfig:
        url_path: str
        path: str
        cache_headers: bool = True

    http_mod.StaticPathConfig = StaticPathConfig

    def _dr_async_get(hass: Any) -> _DeviceRegistry:
        reg = getattr(hass, "_device_registry", None)
        if reg is None:
            reg = _DeviceRegistry()
            hass._device_registry = reg
        return reg

    dr_mod.DeviceInfo = DeviceInfo
    dr_mod.async_get = _dr_async_get
    ep_mod.AddEntitiesCallback = Callable[[Any], None]

    class RestoreEntity:
        _last_state: Any = None

        async def async_added_to_hass(self) -> None:
            return None

        async def async_get_last_state(self) -> Any:
            return self._last_state

    rs_mod.RestoreEntity = RestoreEntity

    class _PassThroughSelector:
        def __init__(self, config: Any = None) -> None:
            self.config = config

        def __call__(self, value: Any) -> Any:
            return value

    class NumberSelectorMode(StrEnum):
        BOX = "box"

    class SelectSelectorMode(StrEnum):
        LIST = "list"
        DROPDOWN = "dropdown"

    class TextSelectorType(StrEnum):
        URL = "url"
        PASSWORD = "password"
        TEXT = "text"

    sel_mod.BooleanSelector = _PassThroughSelector
    sel_mod.NumberSelector = _PassThroughSelector
    sel_mod.NumberSelectorConfig = lambda **kw: kw
    sel_mod.NumberSelectorMode = NumberSelectorMode
    sel_mod.SelectOptionDict = dict
    sel_mod.SelectSelector = _PassThroughSelector
    sel_mod.SelectSelectorConfig = lambda **kw: kw
    sel_mod.SelectSelectorMode = SelectSelectorMode
    sel_mod.TextSelector = _PassThroughSelector
    sel_mod.TextSelectorConfig = lambda **kw: kw
    sel_mod.TextSelectorType = TextSelectorType

    class DataUpdateCoordinator(Generic[_T]):
        def __init__(
            self,
            hass: Any,
            logger: Any,
            *,
            name: str,
            config_entry: Any = None,
            update_interval: timedelta | None = None,
        ) -> None:
            self.hass = hass
            self.logger = logger
            self.name = name
            self.config_entry = config_entry
            self.update_interval = update_interval
            self.data: Any = None

        async def _async_update_data(self) -> _T:
            raise NotImplementedError

        async def async_config_entry_first_refresh(self) -> None:
            self.data = await self._async_update_data()

        async def async_request_refresh(self) -> None:
            self.data = await self._async_update_data()

        def async_set_updated_data(self, data: _T) -> None:
            self.data = data

    class CoordinatorEntity(Generic[_T]):
        def __init__(self, coordinator: _T) -> None:
            self.coordinator = coordinator

        async def async_added_to_hass(self) -> None:
            return None

    uc_mod.DataUpdateCoordinator = DataUpdateCoordinator
    uc_mod.CoordinatorEntity = CoordinatorEntity

    @dataclass(frozen=True, kw_only=True)
    class _BaseDesc:
        key: str
        translation_key: str | None = None
        icon: str | None = None
        device_class: Any = None
        state_class: Any = None
        native_unit_of_measurement: Any = None
        suggested_display_precision: int | None = None
        entity_category: Any = None
        entity_registry_enabled_default: bool = True

    class SensorDeviceClass(StrEnum):
        DISTANCE = "distance"
        DURATION = "duration"
        TEMPERATURE = "temperature"
        TIMESTAMP = "timestamp"
        VOLTAGE = "voltage"

    class SensorStateClass(StrEnum):
        MEASUREMENT = "measurement"
        TOTAL_INCREASING = "total_increasing"

    class RestoreSensor(RestoreEntity):
        _last_sensor_data: Any = None

        async def async_get_last_sensor_data(self) -> Any:
            return self._last_sensor_data

    sen_mod.RestoreSensor = RestoreSensor
    sen_mod.SensorDeviceClass = SensorDeviceClass
    sen_mod.SensorEntityDescription = _BaseDesc
    sen_mod.SensorStateClass = SensorStateClass

    class BinarySensorDeviceClass(StrEnum):
        CONNECTIVITY = "connectivity"
        PROBLEM = "problem"
        RUNNING = "running"
        UPDATE = "update"

    class BinarySensorEntity:
        pass

    bin_mod.BinarySensorDeviceClass = BinarySensorDeviceClass
    bin_mod.BinarySensorEntity = BinarySensorEntity
    bin_mod.BinarySensorEntityDescription = _BaseDesc

    class ButtonEntity:
        pass

    btn_mod.ButtonEntity = ButtonEntity
    btn_mod.ButtonEntityDescription = _BaseDesc

    class Camera:
        def __init__(self) -> None:
            pass

    cam_mod.Camera = Camera
    cam_mod.CameraEntityDescription = _BaseDesc

    class SourceType(StrEnum):
        GPS = "gps"

    class TrackerEntity:
        pass

    dt_mod.SourceType = SourceType
    dt_mod.TrackerEntity = TrackerEntity

    class EventEntity:
        _attr_event_types: list[str] = []
        _last_event_type: str | None = None
        _last_event_attributes: dict[str, Any] | None = None

        def _trigger_event(
            self, event_type: str, event_attributes: dict[str, Any] | None = None
        ) -> None:
            self._last_event_type = event_type
            self._last_event_attributes = dict(event_attributes or {})

    ev_mod.EventEntity = EventEntity

    class ImageEntity:
        def __init__(self, hass: Any) -> None:
            self.hass = hass

    img_mod.ImageEntity = ImageEntity

    class SwitchEntity:
        pass

    sw_mod.SwitchEntity = SwitchEntity
    sw_mod.SwitchEntityDescription = _BaseDesc

    class TextMode(StrEnum):
        TEXT = "text"
        PASSWORD = "password"

    class TextEntity:
        hass: Any = None

    txt_mod.TextEntity = TextEntity
    txt_mod.TextMode = TextMode

    class UpdateEntityFeature(IntFlag):
        INSTALL = 1
        PROGRESS = 4

    class UpdateEntity:
        pass

    upd_mod.UpdateEntity = UpdateEntity
    upd_mod.UpdateEntityFeature = UpdateEntityFeature


_install_ha_shims()
