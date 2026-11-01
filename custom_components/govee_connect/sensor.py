"""Diagnostic sensors: how each device was last reached, and the API requests left today."""

from __future__ import annotations

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import KIND_FAN, KIND_LIGHT, TRANSPORTS
from .coordinator import GoveeConfigEntry, GoveeCoordinator, GoveeDevice
from .entity import GoveeEntity, account_device_info, async_add_devices


async def async_setup_entry(hass: HomeAssistant, entry: GoveeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    if coordinator.platform:
        async_add_entities([ApiRequestsLeft(coordinator)])
    async_add_devices(coordinator, (KIND_LIGHT, KIND_FAN), lambda c, d: [TransportSensor(c, d)], async_add_entities)


class TransportSensor(GoveeEntity, SensorEntity):
    """local (LAN), cloud-live (MQTT) or cloud-api: how the device was last reached."""

    _attr_translation_key = "transport"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = list(TRANSPORTS.values())
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: GoveeCoordinator, device: GoveeDevice) -> None:
        super().__init__(coordinator, device, "transport")

    @property
    def available(self) -> bool:
        return self.device.id in self.coordinator.devices

    @property
    def native_value(self) -> str | None:
        return TRANSPORTS.get(self.device.transport or "")


class ApiRequestsLeft(CoordinatorEntity[GoveeCoordinator], SensorEntity):
    """The Platform API's remaining requests today, from its response headers."""

    _attr_has_entity_name = True
    _attr_translation_key = "api_requests_left"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: GoveeCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_api_requests_left"
        self._attr_device_info = account_device_info(coordinator)

    @property
    def native_value(self) -> int | None:
        day = (self.coordinator.platform.rate if self.coordinator.platform else {}).get("day")
        try:
            return int(day) if day is not None else None
        except ValueError:
            return None

    @property
    def extra_state_attributes(self) -> dict[str, str | bool | None]:
        p = self.coordinator.platform
        return {"this_minute": p.rate.get("minute") if p else None, "key_rejected": bool(p and p.key_rejected)}
