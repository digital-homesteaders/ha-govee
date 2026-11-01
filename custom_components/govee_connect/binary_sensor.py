"""The account's live connection (AWS IoT MQTT) as a connectivity sensor."""

from __future__ import annotations

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .coordinator import GoveeConfigEntry, GoveeCoordinator
from .entity import account_device_info


async def async_setup_entry(hass: HomeAssistant, entry: GoveeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_entities([LiveConnection(entry.runtime_data)])


class LiveConnection(CoordinatorEntity[GoveeCoordinator], BinarySensorEntity):
    _attr_has_entity_name = True
    _attr_translation_key = "live_connection"
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: GoveeCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.config_entry.entry_id}_live_connection"
        self._attr_device_info = account_device_info(coordinator)

    @property
    def available(self) -> bool:
        return True

    @property
    def is_on(self) -> bool:
        return bool(self.coordinator.iot and self.coordinator.iot.connected)

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        iot = self.coordinator.iot
        return {"failures": iot.failures if iot else None, "last_error": iot.last_error if iot else None,
                "needs_sign_in": self.coordinator.needs_sign_in}
