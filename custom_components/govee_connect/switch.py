"""A per-device 'Prefer Bluetooth' switch: when on, the device is driven BLE-first (above LAN and the
live cloud link) while it's in range, instead of BLE being only the LAN/live fallback. Added only when
the Bluetooth transport is enabled in Options. Turning it on/off still reads the device's state back,
so the entity and its transport sensor update whichever way the device is controlled."""

from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from .const import KIND_FAN, KIND_LIGHT
from .coordinator import GoveeConfigEntry, GoveeCoordinator, GoveeDevice
from .entity import GoveeEntity, async_add_devices


async def async_setup_entry(hass: HomeAssistant, entry: GoveeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    coordinator = entry.runtime_data
    if not coordinator.ble_enabled:
        return  # no Bluetooth transport -> the preference would do nothing
    async_add_devices(coordinator, (KIND_LIGHT, KIND_FAN), lambda c, d: [PreferBluetoothSwitch(c, d)], async_add_entities)


class PreferBluetoothSwitch(GoveeEntity, SwitchEntity):
    """Route this device over Bluetooth first (when in range) rather than as the LAN/live fallback."""

    _attr_translation_key = "prefer_bluetooth"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator: GoveeCoordinator, device: GoveeDevice) -> None:
        super().__init__(coordinator, device, "prefer_bluetooth")

    @property
    def available(self) -> bool:
        # A config preference stays settable even while the device is offline or out of BLE range.
        return self.device.id in self.coordinator.devices

    @property
    def is_on(self) -> bool:
        return self.coordinator.ble_prefers(self.device)

    async def async_turn_on(self, **kwargs: Any) -> None:
        self.coordinator.set_ble_prefer(self.device, True)
        self.async_write_ha_state()

    async def async_turn_off(self, **kwargs: Any) -> None:
        self.coordinator.set_ble_prefer(self.device, False)
        self.async_write_ha_state()
