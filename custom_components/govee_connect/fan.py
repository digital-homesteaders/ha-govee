"""Govee fans: power goes live; speed, modes and oscillation need the Govee API key."""

from __future__ import annotations

from typing import Any

from homeassistant.components.fan import FanEntity, FanEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import mapping
from .const import KIND_FAN
from .coordinator import GoveeConfigEntry, GoveeCoordinator, GoveeDevice
from .entity import GoveeEntity, async_add_devices


async def async_setup_entry(hass: HomeAssistant, entry: GoveeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_devices(entry.runtime_data, (KIND_FAN,), lambda c, d: [GoveeFan(c, d)], async_add_entities)


class GoveeFan(GoveeEntity, FanEntity):
    _attr_name = None

    def __init__(self, coordinator: GoveeCoordinator, device: GoveeDevice) -> None:
        super().__init__(coordinator, device, "fan")

    @property
    def _view(self) -> mapping.FanView:
        return mapping.fan_view(self.device.state, self.device.caps)

    @property
    def supported_features(self) -> FanEntityFeature:
        caps = self.device.caps
        f = FanEntityFeature.TURN_ON | FanEntityFeature.TURN_OFF
        if caps.get("speeds") and caps.get("speedMode") is not None:
            f |= FanEntityFeature.SET_SPEED
        if mapping.preset_modes(caps):
            f |= FanEntityFeature.PRESET_MODE
        if "oscillationToggle" in (caps.get("instances") or []):
            f |= FanEntityFeature.OSCILLATE
        return f

    @property
    def speed_count(self) -> int:
        return len(self.device.caps.get("speeds") or []) or 1

    @property
    def preset_modes(self) -> list[str] | None:
        return mapping.preset_modes(self.device.caps) or None

    @property
    def is_on(self) -> bool | None:
        return self._view.is_on

    @property
    def percentage(self) -> int | None:
        return self._view.percentage

    @property
    def preset_mode(self) -> str | None:
        return self._view.preset

    @property
    def oscillating(self) -> bool | None:
        return self._view.oscillating

    async def _send(self, build: Any) -> None:
        await self.coordinator.async_command(self.device, build)

    async def async_turn_on(self, percentage: int | None = None, preset_mode: str | None = None, **kwargs: Any) -> None:
        dev = self.device
        if preset_mode:
            await self._send(lambda: mapping.plan_fan_mode(dev.state, dev.caps, preset_mode))
        elif percentage is not None:
            await self._send(lambda: mapping.plan_fan_percentage(dev.caps, percentage))
        else:
            await self._send(lambda: mapping.plan_power(True))

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self._send(lambda: mapping.plan_power(False))

    async def async_set_percentage(self, percentage: int) -> None:
        await self._send(lambda: mapping.plan_fan_percentage(self.device.caps, percentage))

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        dev = self.device
        await self._send(lambda: mapping.plan_fan_mode(dev.state, dev.caps, preset_mode))

    async def async_oscillate(self, oscillating: bool) -> None:
        await self._send(lambda: mapping.plan_oscillation(oscillating))
