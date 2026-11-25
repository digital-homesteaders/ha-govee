"""Govee lights: power, brightness, colour, colour temperature, scenes as effects, flash.

Scenes (Govee's and DIY, from the API key) are the effect list. On a light controlled over the
LAN, Govee's own scenes run locally from the model's scene library. A light doesn't say which
scene runs, but it reports a mode number the integration learns per light, so a scene started
elsewhere shows as the `scene` attribute "unknown".
"""

from __future__ import annotations

import logging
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

from . import ble_codec, mapping
from .const import FLASH_LONG_TIMES, KIND_LIGHT
from .coordinator import GoveeConfigEntry, GoveeCoordinator, GoveeDevice
from .entity import GoveeEntity, async_add_devices

_LOGGER = logging.getLogger(__name__)

# Lights that split into independent zones (extra light entities beside the main one). The H60B0
# "Uplighter Floor Lamp": the main entity is the whole-lamp power/brightness + downlight ("lower")
# colour/CT; a Side (per-segment RGB) and a Ripple (music effects) entity are added beside it.
ZONE_LIGHT_MODELS = {"H60B0"}

SERVICE_NEXT = "next_scene"
SERVICE_PREVIOUS = "previous_scene"
SERVICE_SET_SCENE = "set_scene"
SERVICE_RIPPLE_COLORS = "set_ripple_colors"
SERVICE_SET_SEGMENT = "set_segment"
ATTR_SCENES = "scenes"
ATTR_NAME = "name"
ATTR_COLORS = "colors"
ATTR_SEGMENTS = "segments"
ATTR_RGB_COLOR = "rgb_color"
ATTR_BRIGHTNESS_PCT = "brightness"


def _light_entities(coordinator: GoveeCoordinator, device: GoveeDevice) -> list[GoveeEntity]:
    entities: list[GoveeEntity] = [GoveeLight(coordinator, device)]
    if device.sku.upper() in ZONE_LIGHT_MODELS:
        entities.append(GoveeSideLight(coordinator, device))
        entities += [GoveeSideSegmentLight(coordinator, device, i) for i in range(ble_codec.SIDE_SEGMENTS)]
        entities.append(GoveeRippleLight(coordinator, device))
    return entities


async def async_setup_entry(hass: HomeAssistant, entry: GoveeConfigEntry, async_add_entities: AddConfigEntryEntitiesCallback) -> None:
    async_add_devices(entry.runtime_data, (KIND_LIGHT,), _light_entities, async_add_entities)
    platform = entity_platform.async_get_current_platform()
    cycle = {vol.Optional(ATTR_SCENES): vol.All(cv.ensure_list, [cv.string])}
    # Several light entities now share this platform (the main lamp plus the H60B0 zone lights), so each
    # entity service is gated by a feature only its implementers advertise, or a device/area-wide call
    # would fan out to siblings that don't implement the method and abort. The scene methods live on the
    # main GoveeLight, which uniquely advertises FLASH; set_ripple_colors is EFFECT-gated (narrowing it to
    # the main lamp + the ripple zone) and the main lamp carries a stub that reports it clearly.
    scene = [LightEntityFeature.FLASH]
    platform.async_register_entity_service(SERVICE_NEXT, cycle, "async_next_scene", required_features=scene)  # type: ignore[arg-type]
    platform.async_register_entity_service(SERVICE_PREVIOUS, cycle, "async_previous_scene", required_features=scene)  # type: ignore[arg-type]
    platform.async_register_entity_service(SERVICE_SET_SCENE, {vol.Required(ATTR_NAME): cv.string}, "async_set_scene", required_features=scene)  # type: ignore[arg-type,dict-item]
    palette = {vol.Required(ATTR_COLORS): vol.All(cv.ensure_list, [cv.string])}
    platform.async_register_entity_service(SERVICE_RIPPLE_COLORS, palette, "async_set_ripple_colors", required_features=[LightEntityFeature.EFFECT])  # type: ignore[arg-type]
    # Segment control: on the main GoveeLight only (zone sub-entities have their own commands with
    # different encoding). Gated by FLASH + HS support in the handler; the schema validates shape.
    segment = {
        vol.Required(ATTR_SEGMENTS): vol.All(cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=1))]),
        vol.Optional(ATTR_RGB_COLOR): vol.All(cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=0, max=255))], vol.Length(min=3, max=3)),
        vol.Optional(ATTR_BRIGHTNESS_PCT): vol.All(vol.Coerce(int), vol.Range(min=0, max=100)),
    }
    platform.async_register_entity_service(SERVICE_SET_SEGMENT, segment, "async_set_segment", required_features=scene)  # type: ignore[arg-type]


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

    async def async_set_ripple_colors(self, colors: list[str]) -> None:
        # The ripple palette belongs to the H60B0 Ripple entity; this EFFECT-gated service also matches
        # the main lamp when it has scenes, so an area/device call lands here too. Silent skip (not
        # raise) so the same area call still succeeds on the Ripple sibling.
        _LOGGER.debug("Govee: %s: set_ripple_colors doesn't apply to the main light; skipping", self.device.name)

    async def async_set_segment(
        self, segments: list[int], rgb_color: list[int] | None = None, brightness: int | None = None
    ) -> None:
        dev = self.device
        if not dev.caps.get("segments"):
            raise HomeAssistantError(f"{dev.name}: this device has no addressable segments (Govee API key needed, or not a segmented RGBIC strip)")
        rgb = {"r": rgb_color[0], "g": rgb_color[1], "b": rgb_color[2]} if rgb_color else None
        await self.coordinator.async_command(
            dev, lambda: mapping.plan_segment(dev.caps, list(segments), rgb=rgb, brightness=brightness)
        )


def _scaled_rgb(hs: tuple[float, float], brightness: int) -> dict[str, int]:
    """An HS colour scaled by a 0-255 brightness to the RGB the side zone wants (the H60B0 side has no
    separate brightness channel, so brightness is baked into the colour)."""
    full = mapping.hs_to_rgb(hs[0], hs[1])
    scale = max(0, min(255, int(brightness))) / 255
    return {k: round(v * scale) for k, v in full.items()}


def _parse_color(text: str) -> dict[str, int]:
    """A `RRGGBB` (or `#RRGGBB`) hex string to an RGB dict, for the ripple-palette service."""
    h = text.strip().lstrip("#")
    if len(h) != 6:
        raise HomeAssistantError(f"'{text}' is not a 6-digit RRGGBB hex colour")
    try:
        n = int(h, 16)
    except ValueError as err:
        raise HomeAssistantError(f"'{text}' is not a 6-digit RRGGBB hex colour") from err
    return {"r": (n >> 16) & 0xFF, "g": (n >> 8) & 0xFF, "b": n & 0xFF}


class _GoveeZoneLight(GoveeEntity, LightEntity):
    """A single zone of a multi-zone light (H60B0 side / side segment / ripple). State is optimistic —
    the device reports only aggregate state — and commands go over BLE/LAN only (no cloud-API form)."""

    _zone = ""

    def __init__(self, coordinator: GoveeCoordinator, device: GoveeDevice) -> None:
        super().__init__(coordinator, device, self._zone)

    @property
    def available(self) -> bool:
        # Zone commands have NO IoT/API form (ptReal frames go only over LAN or BLE), so the entity
        # must only show controllable when at least one of those transports can reach the device;
        # otherwise every turn_on raises HomeAssistantError even though the main lamp is "online".
        if not super().available:
            return False
        return bool(self.coordinator.lan_usable(self.device)) or self.coordinator.ble_usable(self.device) is not None

    @property
    def _state(self) -> dict[str, Any]:
        return self.device.zones.get(self._zone, {})

    @property
    def is_on(self) -> bool | None:
        # A zone is on only when the whole lamp is on AND the zone itself is on; turning the lamp off
        # turns every zone off. Until the zone has been set, it follows the lamp (so it isn't shown
        # "off" while the lamp is on).
        if not self.device.state.get("onOff"):
            return False
        on = self._state.get("on")
        return True if on is None else bool(on)


class _GoveeSideZoneLight(_GoveeZoneLight):
    """Common colour/brightness behaviour for the whole side and for a single side segment; subclasses
    supply the segment mask and the set of dev.zones keys their write updates."""

    _attr_color_mode = ColorMode.HS
    _attr_supported_color_modes = {ColorMode.HS}
    _mask = ble_codec.SIDE_ALL

    @property
    def brightness(self) -> int | None:
        return self._state.get("brightness", 255)

    @property
    def hs_color(self) -> tuple[float, float] | None:
        hs = self._state.get("hs")
        return (hs[0], hs[1]) if hs else None

    def _updates(self, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """The dev.zones keys this entity's write sets (its own; the whole-side master also sets every
        segment so they track the colour it painted across all of them)."""
        return {self._zone: state}

    async def async_turn_on(self, **kwargs: Any) -> None:
        hs = kwargs.get(ATTR_HS_COLOR) or self._state.get("hs") or (0.0, 0.0)
        bri = kwargs.get(ATTR_BRIGHTNESS)
        bri = self._state.get("brightness", 255) if bri is None else bri
        rgb = _scaled_rgb(hs, int(bri))
        await self.coordinator.async_zone_frames(
            self.device,
            [ble_codec.side_color(rgb, mask=self._mask)],
            self._updates({"on": True, "hs": list(hs), "brightness": int(bri)}),
            label=str(self.name or "Side"),
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_zone_frames(
            self.device,
            [ble_codec.side_color({"r": 0, "g": 0, "b": 0}, mask=self._mask)],
            self._updates({"on": False}),
            label=str(self.name or "Side"),
        )


class GoveeSideLight(_GoveeSideZoneLight):
    """The H60B0 side zone as a whole: one colour across all 8 segments (mask 0xff)."""

    _zone = "side"
    _attr_name = "Side"
    _mask = ble_codec.SIDE_ALL

    def _updates(self, state: dict[str, Any]) -> dict[str, dict[str, Any]]:
        # Painting the whole side sets every segment to the same colour, so the segment entities track it.
        return {self._zone: state, **{f"side{i}": dict(state) for i in range(ble_codec.SIDE_SEGMENTS)}}


class GoveeSideSegmentLight(_GoveeSideZoneLight):
    """One of the H60B0 side zone's 8 segments (addressed by a single bit in the colour command's mask)."""

    def __init__(self, coordinator: GoveeCoordinator, device: GoveeDevice, index: int) -> None:
        self._index = index
        self._zone = f"side{index}"
        self._mask = 1 << index
        self._attr_name = f"Side {index + 1}"
        super().__init__(coordinator, device)


class GoveeRippleLight(_GoveeZoneLight):
    """The H60B0 ripple zone: music-reactive effects (the 8 presets are the effect list) plus a custom
    colour — setting a colour, or the set_ripple_colors service, uploads a palette for the Custom effect."""

    _zone = "ripple"
    _attr_name = "Ripple"
    _attr_color_mode = ColorMode.HS
    _attr_supported_color_modes = {ColorMode.HS}
    _attr_supported_features = LightEntityFeature.EFFECT
    _attr_effect_list = list(ble_codec.RIPPLE_EFFECTS)

    @property
    def effect(self) -> str | None:
        return self._state.get("effect")

    @property
    def hs_color(self) -> tuple[float, float] | None:
        hs = self._state.get("hs")
        return (hs[0], hs[1]) if hs else None

    @property
    def brightness(self) -> int | None:
        # HS colour mode implies a brightness channel; the zone has none, so brightness scales the
        # Custom palette's colours (like the side zone does).
        return self._state.get("brightness", 255)

    async def _apply_custom(self, colors: list[dict[str, int]], *, hs: list[float] | None, brightness: int) -> None:
        scale = max(0, min(255, brightness)) / 255
        scaled = [{k: round(v * scale) for k, v in c.items()} for c in colors]
        frames = [ble_codec.music_mode(True), *ble_codec.ripple_palette(scaled), ble_codec.ripple_effect(ble_codec.RIPPLE_CUSTOM)]
        state: dict[str, Any] = {"on": True, "effect": "Custom", "brightness": brightness}
        if hs is not None:
            state["hs"] = hs
        await self.coordinator.async_zone_frames(self.device, frames, {self._zone: state}, label="Ripple")

    async def async_turn_on(self, **kwargs: Any) -> None:
        hs = kwargs.get(ATTR_HS_COLOR)
        bri = kwargs.get(ATTR_BRIGHTNESS)
        if hs is not None or bri is not None:  # a colour and/or brightness runs the Custom palette
            hs = hs or self._state.get("hs") or (0.0, 0.0)
            bri = self._state.get("brightness", 255) if bri is None else bri
            await self._apply_custom([mapping.hs_to_rgb(hs[0], hs[1])], hs=[hs[0], hs[1]], brightness=int(bri))
            return
        effect = kwargs.get(ATTR_EFFECT) or self._state.get("effect") or self._attr_effect_list[0]
        code = ble_codec.RIPPLE_EFFECTS.get(effect)
        if code is None:
            raise HomeAssistantError(f"{self.device.name}: no ripple effect '{effect}'")
        if code == ble_codec.RIPPLE_CUSTOM:  # Custom needs a palette; keep the last colour or default
            hs = self._state.get("hs")
            await self._apply_custom(
                [mapping.hs_to_rgb(hs[0], hs[1])] if hs else [], hs=hs, brightness=self._state.get("brightness", 255)
            )
            return
        await self.coordinator.async_zone_frames(
            self.device, [ble_codec.music_mode(True), ble_codec.ripple_effect(code)],
            {self._zone: {"on": True, "effect": effect}}, label="Ripple",
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        await self.coordinator.async_zone_frames(
            self.device, [ble_codec.music_mode(False)], {self._zone: {"on": False}}, label="Ripple"
        )

    async def async_set_ripple_colors(self, colors: list[str]) -> None:
        """Set the ripple Custom palette to up to 7 colours (RRGGBB hex) and run the Custom effect."""
        rgbs = [_parse_color(c) for c in colors]
        await self._apply_custom(rgbs, hs=None, brightness=255)
