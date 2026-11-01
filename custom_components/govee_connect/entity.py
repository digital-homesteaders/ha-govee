"""Base entity, device info and adding entities for devices found later."""

from __future__ import annotations

from collections.abc import Callable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceEntryType, DeviceInfo
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import GoveeCoordinator, GoveeDevice


def account_device_info(coordinator: GoveeCoordinator) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, coordinator.config_entry.entry_id)},
        name="Govee account",
        manufacturer="Govee",
        model="Cloud account",
        entry_type=DeviceEntryType.SERVICE,
    )


class GoveeEntity(CoordinatorEntity[GoveeCoordinator]):
    """An entity of one Govee device."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: GoveeCoordinator, device: GoveeDevice, key: str) -> None:
        super().__init__(coordinator)
        self._device = device
        self._attr_unique_id = f"{device.id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device.id)},
            name=device.name,
            manufacturer="Govee",
            model=device.sku,
            model_id=device.sku,
        )

    @property
    def device(self) -> GoveeDevice:
        """The device as the coordinator holds it now (rediscovery may replace the object)."""
        return self.coordinator.devices.get(self._device.id, self._device)

    @property
    def available(self) -> bool:
        # No verdict (None) counts as online: some devices never say.
        return super().available and self.device.id in self.coordinator.devices and self.device.online is not False


@callback
def async_add_devices(
    coordinator: GoveeCoordinator,
    kinds: tuple[str, ...],
    factory: Callable[[GoveeCoordinator, GoveeDevice], list[GoveeEntity]],
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Entities for each device of these kinds, now and when rediscovery finds new ones."""
    added: set[str] = set()

    @callback
    def add_new() -> None:
        new: list[GoveeEntity] = []
        for device in list(coordinator.devices.values()):
            if device.kind in kinds and device.id not in added:
                added.add(device.id)
                new.extend(factory(coordinator, device))
        if new:
            async_add_entities(new)

    add_new()
    coordinator.config_entry.async_on_unload(coordinator.async_add_listener(add_new))
