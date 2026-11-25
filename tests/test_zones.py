"""H60B0 multi-zone light: the side (per-segment RGB) and ripple (music effects) zones.

Protocol reverse-engineered from an HCI capture and validated cloud-free over LAN (2026-11-15); these
tests pin the encoders, the zone send path (BLE/LAN only, no cloud API), and the two zone entities.
"""

from __future__ import annotations

import base64

import pytest
from homeassistant.components.light import ColorMode, LightEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.govee_connect import ble_codec
from custom_components.govee_connect.const import KIND_LIGHT
from custom_components.govee_connect.coordinator import GoveeDevice
from custom_components.govee_connect.light import (
    GoveeLight,
    GoveeRippleLight,
    GoveeSideLight,
    GoveeSideSegmentLight,
    _light_entities,
)

from .conftest import LIGHT, FakeBle, FakeLan, setup


async def test_offline_device_stays_available_when_in_ble_range(hass: HomeAssistant) -> None:
    # A device the network calls offline (Wi-Fi/cloud down) must stay controllable — its entity
    # available — while it's in Bluetooth range, or the greyed control blocks the BLE command that works.
    _entry, coord = await setup(hass, ble=True)
    dev = coord.devices[LIGHT]
    light = GoveeLight(coord, dev)
    dev.online = False  # the network says offline and keeps saying so (persists across a restart)
    assert light.available is False  # offline and out of BLE range -> unavailable
    FakeBle.instances[0].in_range.add(ble_codec.mac_of(dev.id))  # a proxy/adapter now hears it
    assert light.available is True  # BLE reachability keeps it available
    dev.online = True  # back on the network -> available regardless of BLE
    FakeBle.instances[0].in_range.discard(ble_codec.mac_of(dev.id))
    assert light.available is True

pytestmark = pytest.mark.usefixtures("fakes")

H60B0 = "AA:BB:CC:DD:EE:FF:60:B0"


def _decoded(frames_b64: list[str]) -> list[bytes]:
    return [base64.b64decode(f) for f in frames_b64]


def _hexframe(s: str) -> bytes:
    return bytes(int(x, 16) for x in s.split())


def _add_h60b0(coord) -> GoveeDevice:
    dev = GoveeDevice(id=H60B0, sku="H60B0", name="Uplighter", kind=KIND_LIGHT)
    dev.state["onOff"] = 1
    coord.devices[dev.id] = dev
    return dev


def test_zone_encoders_match_the_capture() -> None:
    assert ble_codec.side_color({"r": 255, "g": 0, "b": 0})[:11] == bytes(
        [0x33, 0x05, 0x2C, 0x02, 0x01, 0xFF, 0x00, 0x00, 0x00, 0x00, 0xFF]
    )
    # The last payload byte is the 8-segment mask.
    assert ble_codec.side_color({"r": 0, "g": 0, "b": 255}, mask=0x0F)[10] == 0x0F
    assert ble_codec.music_mode(True)[:4] == bytes([0x33, 0x30, 0x02, 0x01])
    assert ble_codec.music_mode(False)[:4] == bytes([0x33, 0x30, 0x02, 0x00])
    assert ble_codec.ripple_effect(ble_codec.RIPPLE_EFFECTS["Bloom"])[:5] == bytes([0x33, 0x05, 0x13, 0x72, 0x63])
    assert list(ble_codec.RIPPLE_EFFECTS) == [
        "Custom", "Rippling", "Hopping", "Flowing Light", "Luminous", "Bloom", "Rhythm", "Shiny"
    ]


async def test_h60b0_gets_the_zone_light_entities(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    ents = _light_entities(coord, dev)
    # main lamp + whole-side + 8 side segments + ripple.
    assert len(ents) == 1 + 1 + ble_codec.SIDE_SEGMENTS + 1
    assert sum(isinstance(e, GoveeSideLight) for e in ents) == 1
    assert sum(isinstance(e, GoveeSideSegmentLight) for e in ents) == ble_codec.SIDE_SEGMENTS
    assert sum(isinstance(e, GoveeRippleLight) for e in ents) == 1
    # The 8 segments are named Side 1..Side 8 with distinct unique ids.
    segs = [e for e in ents if isinstance(e, GoveeSideSegmentLight)]
    assert [e.name for e in segs] == [f"Side {i + 1}" for i in range(ble_codec.SIDE_SEGMENTS)]
    assert len({e.unique_id for e in ents}) == len(ents)
    # A normal light gets exactly one entity (no zones).
    assert len(_light_entities(coord, coord.devices[LIGHT])) == 1


async def test_zone_entity_unavailable_without_lan_or_ble(hass: HomeAssistant) -> None:
    # Zone commands have no cloud/API form: the entity must only show as available when LAN or BLE
    # can actually reach the device. A device online over IoT but with no LAN scan answer and BLE
    # off/out of range would otherwise look controllable and fail every turn_on.
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    side = GoveeSideLight(coord, dev)
    ripple = GoveeRippleLight(coord, dev)
    # IoT up, no LAN answer, BLE out of range: zones are unavailable even though the main entity is on.
    assert side.available is False and ripple.available is False
    # LAN scan answers: zones become available.
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}
    assert side.available is True and ripple.available is True
    # LAN goes stale, BLE in range: still available.
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now() - 10_000}
    FakeBle.instances[0].in_range.add(ble_codec.mac_of(dev.id))
    assert side.available is True and ripple.available is True


async def test_side_zone_colour_over_lan_with_segment_mask(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}  # LAN reachable
    coord.iot.connected = False
    side = GoveeSideLight(coord, dev)
    await side.async_turn_on(hs_color=(0.0, 100.0), brightness=255)  # red
    ip, cmd, data = coord.lan.commands[-1]
    assert (ip, cmd) == ("192.0.2.7", "ptReal")
    frame = _decoded(data["command"])[0]
    assert frame[:6] == bytes([0x33, 0x05, 0x2C, 0x02, 0x01, 0xFF]) and frame[10] == ble_codec.SIDE_ALL
    assert dev.zones["side"] == {"on": True, "hs": [0.0, 100.0], "brightness": 255}
    assert side.is_on and side.hs_color == (0.0, 100.0)
    # Turn-off paints the side black (no cloud involved).
    await side.async_turn_off()
    off = _decoded(coord.lan.commands[-1][2]["command"])[0]
    assert off[:9] == bytes([0x33, 0x05, 0x2C, 0x02, 0x01, 0x00, 0x00, 0x00, 0x00])
    assert side.is_on is False


async def test_zone_frames_take_ble_first_when_the_user_prefers_ble(hass: HomeAssistant) -> None:
    # Prefer-Bluetooth makes zones go BLE-first, matching how the normal command path routes it
    # through _ble_mac. Without the preference, LAN is tried first (fast, no connect).
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}  # LAN reachable
    FakeBle.instances[0].in_range.add(ble_codec.mac_of(dev.id))  # BLE reachable too
    coord.set_ble_prefer(dev, True)
    side = GoveeSideLight(coord, dev)
    await side.async_turn_on(hs_color=(0.0, 100.0), brightness=255)  # red
    # BLE was used, LAN wasn't touched.
    assert FakeBle.instances[0].commands, "prefer-BLE device sent zone frames over BLE"
    assert not FakeLan.instances[0].commands, "LAN was skipped when the user asked for Bluetooth"


async def test_ripple_zone_effect_over_ble(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    FakeBle.instances[0].in_range.add(ble_codec.mac_of(dev.id))  # BLE in range, no LAN
    coord.iot.connected = False
    ripple = GoveeRippleLight(coord, dev)
    assert ripple.effect_list == list(ble_codec.RIPPLE_EFFECTS)
    assert ripple.supported_features & LightEntityFeature.EFFECT
    await ripple.async_turn_on(effect="Bloom")
    mac, frames = FakeBle.instances[0].commands[-1]
    assert mac == ble_codec.mac_of(dev.id)
    assert frames == [ble_codec.music_mode(True), ble_codec.ripple_effect(ble_codec.RIPPLE_EFFECTS["Bloom"])]
    assert dev.zones["ripple"] == {"on": True, "effect": "Bloom"} and ripple.effect == "Bloom"


async def test_zone_command_never_falls_back_to_the_api(hass: HomeAssistant) -> None:
    # Zone commands have no Platform-API form, so with neither LAN nor BLE reachable they must fail
    # cleanly and roll back the optimistic state, NOT spend API quota.
    from .conftest import FakePlatform

    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord.iot.connected = False  # no LAN address, BLE not in range
    side = GoveeSideLight(coord, dev)
    with pytest.raises(HomeAssistantError):
        await side.async_turn_on(hs_color=(120.0, 100.0))
    assert FakePlatform.instances[0].controls == [], "no API quota spent on a zone command"
    assert "side" not in dev.zones or dev.zones["side"] == {}, "optimistic state rolled back on failure"


async def test_side_is_on_follows_the_lamp_until_set(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    side = GoveeSideLight(coord, dev)
    dev.state["onOff"] = 1
    assert side.is_on is True  # never set -> follows the whole lamp
    dev.state["onOff"] = 0
    assert side.is_on is False
    assert side.color_mode == ColorMode.HS
    # A zone set ON still reads off once the whole lamp is powered off (master AND zone).
    dev.zones["side"] = {"on": True}
    assert side.is_on is False  # lamp still off
    dev.state["onOff"] = 1
    assert side.is_on is True


async def test_side_segment_addresses_one_segment_by_mask(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}
    coord.iot.connected = False
    seg = GoveeSideSegmentLight(coord, dev, 2)  # "Side 3"
    assert seg.name == "Side 3"
    await seg.async_turn_on(hs_color=(240.0, 100.0), brightness=255)  # blue
    frame = _decoded(coord.lan.commands[-1][2]["command"])[0]
    assert frame[:5] == bytes([0x33, 0x05, 0x2C, 0x02, 0x01])
    assert frame[10] == 1 << 2  # only segment index 2 is set in the mask
    assert dev.zones["side2"]["on"] is True and dev.zones["side2"]["hs"] == [240.0, 100.0]
    assert "side" not in dev.zones  # the whole-side master was not touched
    assert seg.is_on and seg.hs_color == (240.0, 100.0)


async def test_whole_side_paints_every_segment(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}
    coord.iot.connected = False
    master = GoveeSideLight(coord, dev)
    await master.async_turn_on(hs_color=(120.0, 100.0), brightness=255)  # green across all segments
    frame = _decoded(coord.lan.commands[-1][2]["command"])[0]
    assert frame[10] == ble_codec.SIDE_ALL  # one frame, every segment
    assert dev.zones["side"]["hs"] == [120.0, 100.0]
    for i in range(ble_codec.SIDE_SEGMENTS):  # each segment entity now tracks the colour painted
        assert dev.zones[f"side{i}"] == {"on": True, "hs": [120.0, 100.0], "brightness": 255}


def test_ripple_custom_palette_encoder_matches_the_capture() -> None:
    # The app uploads the 7-colour default rainbow for the Custom (0x30) effect; these two a3 lines are
    # byte-for-byte from the 2026-11-15 HCI capture (checksums included).
    rainbow = [
        {"r": 0xFF, "g": 0x00, "b": 0x00}, {"r": 0xFF, "g": 0x7F, "b": 0x00}, {"r": 0xFF, "g": 0xFF, "b": 0x00},
        {"r": 0x00, "g": 0xFF, "b": 0x00}, {"r": 0x00, "g": 0x00, "b": 0xFF}, {"r": 0x00, "g": 0xFF, "b": 0xFF},
        {"r": 0x8B, "g": 0x00, "b": 0xFF},
    ]
    assert ble_codec.ripple_palette(rainbow, code=0x30) == [
        _hexframe("a3 00 01 02 41 30 07 ff 00 00 ff 7f 00 ff ff 00 00 ff 00 56"),
        _hexframe("a3 ff 00 00 ff 00 ff ff 8b 00 ff 01 00 00 00 00 00 00 00 d6"),
    ]


async def test_ripple_colour_runs_the_custom_effect_over_ble(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    FakeBle.instances[0].in_range.add(ble_codec.mac_of(dev.id))  # BLE in range, no LAN
    coord.iot.connected = False
    ripple = GoveeRippleLight(coord, dev)
    await ripple.async_turn_on(hs_color=(0.0, 100.0))  # red -> single-colour Custom palette
    _mac, frames = FakeBle.instances[0].commands[-1]
    assert frames[0] == ble_codec.music_mode(True)
    assert frames[-1] == ble_codec.ripple_effect(ble_codec.RIPPLE_CUSTOM)
    assert frames[1][0] == 0xA3  # a palette upload sits between music-on and the effect select
    assert dev.zones["ripple"]["effect"] == "Custom"
    assert ripple.effect == "Custom" and ripple.hs_color == (0.0, 100.0)


async def test_set_ripple_colors_service_builds_the_palette(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}
    coord.iot.connected = False
    ripple = GoveeRippleLight(coord, dev)
    await ripple.async_set_ripple_colors(["FF0000", "0000FF"])  # two-colour palette
    frames = _decoded(coord.lan.commands[-1][2]["command"])
    assert frames[0] == ble_codec.music_mode(True)
    assert frames[-1] == ble_codec.ripple_effect(ble_codec.RIPPLE_CUSTOM)
    palette = ble_codec.ripple_palette([{"r": 0xFF, "g": 0, "b": 0}, {"r": 0, "g": 0, "b": 0xFF}])
    assert frames[1 : 1 + len(palette)] == palette
    assert dev.zones["ripple"]["effect"] == "Custom"


async def test_set_ripple_colors_rejects_a_bad_hex(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}
    coord.iot.connected = False
    ripple = GoveeRippleLight(coord, dev)
    with pytest.raises(HomeAssistantError):
        await ripple.async_set_ripple_colors(["not-a-colour"])


async def test_zone_entities_feature_flags_isolate_the_services(hass: HomeAssistant) -> None:
    # The entity services are feature-gated so a device/area-wide call never fans out to a sibling that
    # can't implement it: scene services need FLASH (only the main lamp), set_ripple_colors needs EFFECT.
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    main = GoveeLight(coord, dev)
    side = GoveeSideLight(coord, dev)
    seg = GoveeSideSegmentLight(coord, dev, 0)
    ripple = GoveeRippleLight(coord, dev)
    assert main.supported_features & LightEntityFeature.FLASH  # scene services reach only this one
    assert not any(e.supported_features & LightEntityFeature.FLASH for e in (side, seg, ripple))
    assert ripple.supported_features & LightEntityFeature.EFFECT
    assert not (side.supported_features & LightEntityFeature.EFFECT)  # side lights excluded from the palette service
    # The EFFECT gate can still land set_ripple_colors on the main lamp (it advertises EFFECT for
    # scenes). The main lamp silently skips (logs debug) so an area-wide call still succeeds on the
    # Ripple sibling instead of failing the whole call.
    await main.async_set_ripple_colors(["FF0000"])  # returns without raising
    # And nothing was sent.
    assert not FakeLan.instances[0].commands and not FakeBle.instances[0].commands


async def test_ripple_brightness_scales_the_custom_palette(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = _add_h60b0(coord)
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.7", "at": coord._now()}
    coord.iot.connected = False
    ripple = GoveeRippleLight(coord, dev)
    assert ripple.brightness == 255  # HS colour mode implies a brightness channel
    await ripple.async_turn_on(hs_color=(0.0, 100.0), brightness=128)  # red at half brightness
    frames = _decoded(coord.lan.commands[-1][2]["command"])
    assert frames[1:2] == ble_codec.ripple_palette([{"r": 128, "g": 0, "b": 0}])  # colour scaled by 128/255
    assert dev.zones["ripple"]["brightness"] == 128 and ripple.brightness == 128
    # A brightness-only change re-runs Custom, keeping the hue.
    await ripple.async_turn_on(brightness=255)
    assert dev.zones["ripple"]["hs"] == [0.0, 100.0] and dev.zones["ripple"]["effect"] == "Custom"
    assert _decoded(coord.lan.commands[-1][2]["command"])[1:2] == ble_codec.ripple_palette([{"r": 255, "g": 0, "b": 0}])
