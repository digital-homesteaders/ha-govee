"""Govee lights: power, brightness, colour, colour temperature, scenes as effects, flash.

Scenes (Govee's and DIY, from the API key) are the effect list. On a light controlled over the
LAN, Govee's own scenes run locally from the model's scene library. A light doesn't say which
scene runs, but it reports a mode number the integration learns per light, so a scene started
elsewhere shows as the `scene` attribute "unknown".
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.light import (
    ATTR_BRIGHTNESS,
    ATTR_COLOR_TEMP_KELVIN,
    ATTR_EFFECT,
    ATTR_FLASH,
    ATTR_HS_COLOR,
    EFFECT_OFF,
    FLASH_LONG,
    ColorMode,
    LightEntity,
    LightEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback

from . import mapping
from .const import FLASH_LONG_TIMES, KIND_LIGHT
from .coordinator import GoveeConfigEntry, GoveeCoordinator, GoveeDevice
from .entity import GoveeEntity, async_add_devices

SERVICE_NEXT = "next_scene"
SERVICE_PREVIOUS = "previous_scene"
SERVICE_SET_SCENE = "set_scene"
ATTR_SCENES = "scenes"
ATTR_NAME = "name"


async def async_setup_entry(hass: HomeAssistant, entry: GoveeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_devices(entry.runtime_data, (KIND_LIGHT,), lambda c, d: [GoveeLight(c, d)], async_add_entities)
    platform = entity_platform.async_get_current_platform()
    cycle = {vol.Optional(ATTR_SCENES): vol.All(cv.ensure_list, [cv.string])}
    platform.async_register_entity_service(SERVICE_NEXT, cycle, "async_next_scene")  # type: ignore[arg-type]
    platform.async_register_entity_service(SERVICE_PREVIOUS, cycle, "async_previous_scene")  # type: ignore[arg-type]
    platform.async_register_entity_service(SERVICE_SET_SCENE, {vol.Required(ATTR_NAME): cv.string}, "async_set_scene")  # type: ignore[arg-type,dict-item]


class GoveeLight(GoveeEntity, LightEntity):
    _attr_name = None

    def __init__(self, coordinator: GoveeCoordinator, device: GoveeDevice) -> None:
        super().__init__(coordinator, device, "light")
        self._last_mode = ColorMode.HS
        self._scene_index = -1

    # ---------------------------------------------------------------- what it can do

    @property
    def _view(self) -> mapping.LightView:
        return mapping.light_view(self.device.state)

    @property
    def supported_color_modes(self) -> set[ColorMode]:
        inst = self.device.caps.get("instances")
        if not inst:  # no API key: Govee lights take both
            return {ColorMode.HS, ColorMode.COLOR_TEMP}
        modes = set()
        if "colorRgb" in inst:
            modes.add(ColorMode.HS)
        if "colorTemperatureK" in inst:
            modes.add(ColorMode.COLOR_TEMP)
        if not modes:
            modes.add(ColorMode.BRIGHTNESS if "brightness" in inst else ColorMode.ONOFF)
        return modes

    @property
    def supported_features(self) -> LightEntityFeature:
        return LightEntityFeature.FLASH | (LightEntityFeature.EFFECT if self.device.scenes else LightEntityFeature(0))

    @property
    def min_color_temp_kelvin(self) -> int:
        return int((self.device.caps.get("ct") or mapping.CT_RANGE)[0])

    @property
    def max_color_temp_kelvin(self) -> int:
        return int((self.device.caps.get("ct") or mapping.CT_RANGE)[1])

    @property
    def effect_list(self) -> list[str] | None:
        return mapping.scene_names(self.device.scenes) if self.device.scenes else None

    # ---------------------------------------------------------------- state

    @property
    def is_on(self) -> bool | None:
        return self._view.is_on

    @property
    def brightness(self) -> int | None:
        b = self._view.brightness_pct
        return None if b is None else mapping.pct_to_255(b)

    @property
    def color_mode(self) -> ColorMode:
        supported = self.supported_color_modes
        mode = {"ct": ColorMode.COLOR_TEMP, "hs": ColorMode.HS}.get(self._view.color_mode or "")
        if mode and mode in supported:
            self._last_mode = mode
        if self._last_mode in supported:
            return self._last_mode
        return next(iter(sorted(supported)))

    @property
    def hs_color(self) -> tuple[float, float] | None:
        return self._view.hs

    @property
    def color_temp_kelvin(self) -> int | None:
        return self._view.kelvin

    @property
    def effect(self) -> str | None:
        names = self.effect_list
        if not names:
            return None
        view = self._view
        if not view.scene:
            return EFFECT_OFF
        return view.effect if view.effect in names else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        view = self._view
        return {"scene": view.effect} if view.scene else None

    # ---------------------------------------------------------------- commands

    async def async_turn_on(self, **kwargs: Any) -> None:
        dev = self.device
        if ATTR_FLASH in kwargs:
            await self.coordinator.async_flash(dev, FLASH_LONG_TIMES if kwargs[ATTR_FLASH] == FLASH_LONG else 1)
            return
        scene = None
        effect = kwargs.get(ATTR_EFFECT)
        if effect and effect != EFFECT_OFF:
            names = mapping.scene_names(dev.scenes)
            if effect not in names:
                raise HomeAssistantError(f"{dev.name}: no scene called '{effect}'")
            self._scene_index = names.index(effect)
            scene = self._scene(self._scene_index)
        bri = kwargs.get(ATTR_BRIGHTNESS)
        await self.coordinator.async_command(
            dev,
            lambda: mapping.plan_light_on(
                dev.state,
                dev.caps,
                brightness=None if bri is None else (0 if bri == 0 else mapping.from_255(bri)),
                hs=kwargs.get(ATTR_HS_COLOR),
                kelvin=kwargs.get(ATTR_COLOR_TEMP_KELVIN),
                scene=scene,
            ),
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_command(self.device, lambda: mapping.plan_power(False))

    def _scene(self, index: int) -> list[Any]:
        """Scene `index` under its unique name (a repeated name has " (2)"), as the effect shows it."""
        entry = self.device.scenes[index]
        return [mapping.scene_names(self.device.scenes)[index], entry[1], entry[2]]

    async def _run_scene(self, index: int) -> None:
        dev = self.device
        self._scene_index = index
        scene = self._scene(index)
        await self.coordinator.async_command(dev, lambda: mapping.plan_light_on(dev.state, dev.caps, scene=scene))

    async def _step(self, delta: int, scenes: list[str] | None) -> None:
        """Step through `scenes` (names, each matched as in set_scene) or every scene, wrapping around."""
        dev = self.device
        if not dev.scenes:
            raise HomeAssistantError(f"{dev.name} has no scenes (they need the Govee API key)")
        if scenes:
            order = []
            for q in scenes:
                i = mapping.find_scene(dev.scenes, q)
                if i < 0:
                    raise HomeAssistantError(f"{dev.name}: no scene called '{q}'")
                order.append(i)
        else:
            order = list(range(len(dev.scenes)))
        pos = order.index(self._scene_index) if self._scene_index in order else -1
        # Not on one of them yet: next starts at the first, previous at the last.
        nxt = (0 if delta > 0 else len(order) - 1) if pos < 0 else (pos + delta) % len(order)
        await self._run_scene(order[nxt])

    async def async_next_scene(self, scenes: list[str] | None = None) -> None:
        await self._step(1, scenes)

    async def async_previous_scene(self, scenes: list[str] | None = None) -> None:
        await self._step(-1, scenes)

    async def async_set_scene(self, name: str) -> None:
        """A scene by name: exact (ignoring case), else the first whose name contains it."""
        i = mapping.find_scene(self.device.scenes, name)
        if i < 0:
            raise HomeAssistantError(f"{self.device.name}: no scene called '{name}'")
        await self._run_scene(i)
