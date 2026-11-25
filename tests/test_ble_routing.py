"""BLE as a command transport in the coordinator: it's off by default, sits below LAN and the live
cloud link (LAN -> IoT -> BLE -> API), carries only what's verified per model, and feeds state back."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from custom_components.govee_connect import ble_codec, mapping
from custom_components.govee_connect.ble import BleClient  # the real driver, bound before `fakes` patches it

from .conftest import FAN, LAN_LIGHT, LIGHT, FakeBle, FakePlatform, setup

pytestmark = pytest.mark.usefixtures("fakes")


def _mac(dev_id: str) -> str:
    return ble_codec.mac_of(dev_id)


async def test_ble_off_by_default(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass)
    assert coord.ble is None
    assert FakeBle.instances == []


async def test_ble_starts_when_enabled(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    assert coord.ble is FakeBle.instances[0]
    assert coord.ble.running


async def test_iot_preferred_over_ble(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]
    ble.in_range.add(_mac(LIGHT))  # in range, but the live cloud link is up
    assert coord.command_route(dev) == "iot"
    await coord.async_command(dev, lambda: mapping.plan_power(True))
    assert ble.commands == []
    assert coord.iot.commands  # went over MQTT


async def test_ble_used_when_lan_and_iot_down(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]
    ble.in_range.add(_mac(LIGHT))
    coord.iot.connected = False  # no live link, no LAN address -> BLE
    assert coord.command_route(dev) == "ble"
    await coord.async_command(dev, lambda: mapping.plan_power(True))
    assert ble.commands == [(_mac(LIGHT), [ble_codec.power(True)])]
    assert dev.state["onOff"] == 1


async def test_ble_skipped_when_out_of_range(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]
    coord.iot.connected = False  # device not in BLE range -> straight to API
    assert coord.command_route(dev) == "api"
    await coord.async_command(dev, lambda: mapping.plan_power(True))
    assert ble.commands == []
    assert FakePlatform.instances[0].controls  # API


async def test_ble_failure_falls_back_to_api(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    ble.ok = False  # the BLE link drops at send time
    dev = coord.devices[LIGHT]
    ble.in_range.add(_mac(LIGHT))
    coord.iot.connected = False
    await coord.async_command(dev, lambda: mapping.plan_power(True))
    assert ble.commands  # attempted
    assert FakePlatform.instances[0].controls  # then fell back to the API


async def test_prefer_bt_failure_falls_back_to_lan_not_api(hass: HomeAssistant) -> None:
    # A prefer-Bluetooth device is routed BLE-first even while its LAN link is up. If the BLE send then
    # fails, the fallback must take the normal LAN -> IoT -> API routing (here: the LAN), not jump
    # straight to the rate-limited Platform API.
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    assert coord.lan is not None
    dev = coord.devices[LIGHT]
    dev.state["onOff"] = 1
    ble.in_range.add(_mac(LIGHT))
    ble.ok = False  # the BLE link drops at send time
    coord.set_ble_prefer(dev, True)  # BLE-first despite the LAN being reachable
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.5", "at": coord._now()}
    coord.iot.connected = False  # so the only non-BLE route is the LAN
    assert coord.command_route(dev) == "ble"
    await coord.async_command(dev, lambda: mapping.plan_power(True))
    assert ble.commands, "BLE was attempted first"
    assert any(c[0] == "192.0.2.5" and c[1] == "turn" for c in coord.lan.commands), "fell back to the LAN"
    assert FakePlatform.instances[0].controls == [], "did NOT spend Platform API quota"


async def test_plain_rgb_colour_over_ble(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]  # H6052: pinned 0x0d submode wins over its API segment caps (is_rgbic True)
    assert mapping.is_rgbic(dev.caps)  # the real H6052 caps DO look RGBIC; the pin must still win
    dev.state["onOff"] = 1  # already on, so no power-on-first frame
    ble.in_range.add(_mac(LIGHT))
    coord.iot.connected = False
    rgb = mapping.hs_to_rgb(0.0, 100.0)  # red
    await coord.async_command(dev, lambda: mapping.plan_light_on(dev.state, dev.caps, hs=(0.0, 100.0)))
    assert ble.commands == [(_mac(LIGHT), [ble_codec.color(rgb, "H6052")])]


async def test_rgbic_colour_falls_back_but_ct_is_native(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LAN_LIGHT]  # H6072 RGBIC (segment caps)
    assert mapping.is_rgbic(dev.caps)
    dev.state["onOff"] = 1
    ble.in_range.add(_mac(LAN_LIGHT))
    coord.iot.connected = False
    # Colour: unverified over BLE on RGBIC -> no BLE frame, goes to the API.
    await coord.async_command(dev, lambda: mapping.plan_light_on(dev.state, dev.caps, hs=(120.0, 100.0)))
    assert ble.commands == []
    assert any(cap.get("instance") == "colorRgb" for _, cap in FakePlatform.instances[0].controls)
    # Colour temperature: the native RGBIC command goes over BLE.
    ble.commands.clear()
    await coord.async_command(dev, lambda: mapping.plan_light_on(dev.state, dev.caps, kelvin=4000))
    assert ble.commands == [(_mac(LAN_LIGHT), [ble_codec.ct_native(4000)])]


async def test_fan_speed_over_ble(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[FAN]  # H7111
    ble.in_range.add(_mac(FAN))
    coord.iot.connected = False
    speeds = dev.caps["speeds"]
    await coord.async_command(dev, lambda: mapping.plan_fan_step(dev.caps, 3))
    assert ble.commands == [(_mac(FAN), [ble_codec.fan_speed(speeds[2])])]


async def test_fan_mode_falls_back_to_api_over_ble(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[FAN]
    ble.in_range.add(_mac(FAN))
    coord.iot.connected = False
    modes = [m for m in dev.caps["modes"] if m[1] != dev.caps.get("speedMode")]
    name = mapping.mode_label(modes[0][0])
    await coord.async_command(dev, lambda: mapping.plan_fan_mode(dev.state, dev.caps, name))
    assert ble.commands == []  # non-speed mode isn't verified over BLE
    assert any(cap.get("instance") == "workMode" for _, cap in FakePlatform.instances[0].controls)


async def test_ble_status_updates_state(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]
    ble.report(_mac(LIGHT), {"onOff": 1, "brightness": 40})
    assert dev.state["onOff"] == 1
    assert dev.state["brightness"] == 40
    assert dev.transport == "ble"


async def test_library_scene_over_ble(hass: HomeAssistant) -> None:
    from custom_components.govee_connect import scenes

    from .conftest import LIBRARY_H6072

    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LAN_LIGHT]  # H6072
    coord._libs["H6072"] = scenes.scene_library(LIBRARY_H6072)
    dev.state["onOff"] = 0  # off -> a power-on frame should lead the scene
    ble.in_range.add(_mac(LAN_LIGHT))
    coord.iot.connected = False
    lib = scenes.scene_library(LIBRARY_H6072)
    plan = mapping.Plan(
        send=[{"via": "api", "api": {"type": "devices.capabilities.dynamic_scene", "instance": "lightScene", "value": {"paramId": 1681}}}],
        optimistic={"onOff": 1, "scene": True, "effect": "Sunrise"},
    )
    await coord.async_command(dev, lambda: plan)
    expected = [ble_codec.power(True), *ble_codec.scene_frames("H6072", lib["p"]["1681"])]
    assert ble.commands == [(_mac(LAN_LIGHT), expected)]
    assert FakePlatform.instances[0].controls == [], "the scene ran over BLE, not the API"


async def test_ble_fallback_notes_intent(hass: HomeAssistant) -> None:
    # An item BLE can't do (RGBIC colour) falls to the API; the fallback must note the intent and
    # clear overlapping pending, exactly like the normal API branch, so a stale confirm can't win.
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LAN_LIGHT]  # H6072 RGBIC
    dev.state["onOff"] = 1
    ble.in_range.add(_mac(LAN_LIGHT))
    coord.iot.connected = False
    await coord.async_command(dev, lambda: mapping.plan_light_on(dev.state, dev.caps, hs=(120.0, 100.0)))
    assert ble.commands == []  # nothing went over BLE (colour unsupported on RGBIC)
    assert dev.intent, "the API fallback recorded the command's intent"
    assert any(cap.get("instance") == "colorRgb" for _, cap in FakePlatform.instances[0].controls)


async def test_prefer_bluetooth_switch_routes_ble_first(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]  # H6052
    ble.in_range.add(_mac(LIGHT))
    assert coord.command_route(dev) == "iot", "live cloud wins by default"
    sw = "switch.aura_prefer_bluetooth"
    assert hass.states.get(sw).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": sw}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(sw).state == "on"
    assert coord.ble_prefers(dev)
    assert coord.command_route(dev) == "ble", "preferred -> BLE-first even with live cloud up"
    await coord.async_command(dev, lambda: mapping.plan_power(True))
    assert ble.commands == [(_mac(LIGHT), [ble_codec.power(True)])]
    assert coord.iot.commands == []
    # Status still flows back on the BLE path, whichever way it was turned on/off.
    ble.report(_mac(LIGHT), {"onOff": 1})
    assert dev.state["onOff"] == 1 and dev.transport == "ble"


async def test_prefer_bluetooth_falls_back_when_out_of_range(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    dev = coord.devices[LIGHT]
    coord.set_ble_prefer(dev, True)  # preferred, but the device isn't in BLE range
    assert coord.command_route(dev) == "iot", "out of range -> normal routing still applies"


async def test_prefer_bluetooth_switch_absent_without_ble(hass: HomeAssistant) -> None:
    await setup(hass)  # Bluetooth disabled
    assert hass.states.get("switch.aura_prefer_bluetooth") is None


async def test_fan_command_carries_encrypted_hint(hass: HomeAssistant) -> None:
    # Fans have no …fe00 service but need the V1 handshake; without the hint their plaintext frames
    # would be silently ignored yet reported as sent. The plaintext light must NOT get the hint.
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    fan, light = coord.devices[FAN], coord.devices[LIGHT]
    ble.in_range.update({_mac(FAN), _mac(LIGHT)})
    coord.iot.connected = False
    await coord.async_command(fan, lambda: mapping.plan_fan_step(fan.caps, 3))
    await coord.async_command(light, lambda: mapping.plan_power(True))
    assert ble.encrypted_hints == [True, False]


async def test_ble_sent_item_clears_overlapping_pending(hass: HomeAssistant) -> None:
    # A stale LAN/MQTT command still pending must be dropped when BLE sets the same key, or its late
    # confirmation would revert the BLE result.
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]
    ble.in_range.add(_mac(LIGHT))
    dev.pending = [{"expect": mapping.expect_for("turn", {"val": 0})}]  # an in-flight power-off
    coord.iot.connected = False
    await coord.async_command(dev, lambda: mapping.plan_power(True))  # BLE sends power-on
    assert ble.commands == [(_mac(LIGHT), [ble_codec.power(True)])]
    assert dev.pending == [], "the overlapping stale pending entry was cleared"


async def test_ble_driven_fan_rereads_after_the_cloud_settles(hass: HomeAssistant) -> None:
    # A fan driven over BLE still needs the speed/mode re-read (BLE reads power back but not speed/mode),
    # but the cloud is briefly stale, so the re-read is DELAYED past the settle window rather than run at
    # once (which would read the old state and revert the just-set power).
    from custom_components.govee_connect.const import FAN_REFRESH_BLE_S, FAN_REFRESH_S

    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[FAN]
    dev.state["onOff"] = 0
    ble.in_range.add(_mac(FAN))
    coord.iot.connected = False  # no live/LAN -> BLE
    plan = mapping.Plan(
        send=[{"via": "api", "api": {"instance": "workMode", "value": {"workMode": dev.caps["speedMode"], "modeValue": dev.caps["speeds"][2]}}}],
        optimistic={"onOff": 1},
    )
    await coord.async_command(dev, lambda: plan)
    assert ble.commands, "the speed went over BLE"
    handle = coord._timers.get(f"fan {dev.id}")
    assert handle is not None, "BLE drove it -> still re-read speed/mode (BLE can't read those back)"
    delay = handle.when() - coord.hass.loop.time()
    assert delay > FAN_REFRESH_S, f"at the longer cloud-settle delay (~{FAN_REFRESH_BLE_S}s), not the prompt {FAN_REFRESH_S}s"


async def test_fan_falling_fully_back_to_api_still_rereads(hass: HomeAssistant) -> None:
    # A prefer-BLE fan whose command can't go over BLE (a non-speed mode) falls entirely back to the
    # API, which DID update the cloud, so the speed/mode re-read must still run (it's not BLE-stale).
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[FAN]
    dev.state["onOff"] = 0
    ble.in_range.add(_mac(FAN))
    coord.iot.connected = False
    mode = next(m for m in dev.caps["modes"] if m[1] != dev.caps.get("speedMode"))
    plan = mapping.Plan(
        send=[{"via": "api", "api": {"instance": "workMode", "value": {"workMode": mode[1], "modeValue": 0}}}],
        optimistic={"onOff": 1},
    )
    await coord.async_command(dev, lambda: plan)
    assert ble.commands == [], "the non-speed mode isn't verified over BLE"
    assert FakePlatform.instances[0].controls, "it fell back to the API"
    handle = coord._timers.get(f"fan {dev.id}")
    assert handle is not None, "API drove it -> the cloud is fresh -> re-read it"
    from custom_components.govee_connect.const import FAN_REFRESH_BLE_S

    assert handle.when() - coord.hass.loop.time() < FAN_REFRESH_BLE_S, "promptly (the cloud is already fresh), not delayed"


async def test_ble_confirmed_value_survives_an_api_fallback_error(hass: HomeAssistant) -> None:
    # A mixed command: brightness over BLE (read back + confirmed), colour falls back to the API and
    # fails. The error rollback must NOT revert the brightness the device already confirmed over BLE.
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.govee_connect.api import GoveeApiError

    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LAN_LIGHT]  # H6072 RGBIC: colour falls back, brightness goes over BLE
    dev.state["onOff"] = 1
    dev.state["brightness"] = 10
    ble.in_range.add(_mac(LAN_LIGHT))
    ble.readback = {"brightness": 50}  # the device notifies the new brightness back over BLE
    coord.iot.connected = False
    FakePlatform.instances[0].fail["control"] = GoveeApiError("boom", 500)  # the colour API send fails
    plan = mapping.Plan(
        send=[
            {"via": "api", "cmd": "brightness", "data": {"val": 50}, "api": {"instance": "brightness", "value": 50}},
            {"via": "api", "cmd": "colorwc", "data": {"color": {"r": 0, "g": 255, "b": 0}, "colorTemInKelvin": 0},
             "api": {"type": "devices.capabilities.color_setting", "instance": "colorRgb", "value": {"r": 0, "g": 255, "b": 0}}},
        ],
        optimistic={"brightness": 50, "color": {"r": 0, "g": 255, "b": 0}},
    )
    with pytest.raises(HomeAssistantError):  # the colour fallback error surfaces here
        await coord.async_command(dev, lambda: plan)
    assert ble.commands == [(_mac(LAN_LIGHT), [ble_codec.brightness(50)])], "brightness went over BLE"
    assert dev.state["brightness"] == 50, "a BLE-confirmed value is not rolled back by an API-fallback error"
    assert dev.state["color"] != {"r": 0, "g": 255, "b": 0}, "the unconfirmed colour WAS rolled back"


async def test_ble_driven_value_survives_an_api_fallback_error_without_read_back(hass: HomeAssistant) -> None:
    # Finding 2: a key BLE physically drove (its frames were sent) must NOT be rolled back when a
    # SEPARATE item falls back to the API and fails — even if the device never reported the value back.
    # Here the brightness item carries its own `keys`, so the rollback knows BLE owns it.
    from homeassistant.exceptions import HomeAssistantError

    from custom_components.govee_connect.api import GoveeApiError

    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LAN_LIGHT]  # H6072 RGBIC: colour falls back, brightness goes over BLE
    dev.state["onOff"] = 1
    dev.state["brightness"] = 10
    ble.in_range.add(_mac(LAN_LIGHT))
    # ble.readback stays empty: the device notifies NOTHING back, so protection can't come from a read-back.
    coord.iot.connected = False
    FakePlatform.instances[0].fail["control"] = GoveeApiError("boom", 500)  # the colour API send fails
    plan = mapping.Plan(
        send=[
            {"via": "api", "cmd": "brightness", "data": {"val": 50},
             "api": {"instance": "brightness", "value": 50}, "keys": ["brightness"]},
            {"via": "api", "cmd": "colorwc", "data": {"color": {"r": 0, "g": 255, "b": 0}, "colorTemInKelvin": 0},
             "api": {"type": "devices.capabilities.color_setting", "instance": "colorRgb", "value": {"r": 0, "g": 255, "b": 0}},
             "keys": ["color", "ct", "effect", "scene"]},
        ],
        optimistic={"brightness": 50, "color": {"r": 0, "g": 255, "b": 0}},
    )
    with pytest.raises(HomeAssistantError):
        await coord.async_command(dev, lambda: plan)
    assert ble.commands == [(_mac(LAN_LIGHT), [ble_codec.brightness(50)])], "brightness went over BLE"
    assert dev.state["brightness"] == 50, "a BLE-DRIVEN value survives without any read-back (finding 2)"
    assert dev.state["color"] != {"r": 0, "g": 255, "b": 0}, "the failed colour fallback WAS rolled back"


async def test_ble_readback_is_scoped_per_device(hass: HomeAssistant) -> None:
    # The read-back collector is keyed by MAC, so a BLE report for one device can't land in another
    # device's confirmed-key set (which would corrupt the API-fallback rollback under concurrent sends).
    _entry, coord = await setup(hass, ble=True)
    a = coord.devices[LIGHT]      # one device has a BLE command in flight
    b = coord.devices[LAN_LIGHT]  # the other does not
    coord._ble_readback[_mac(a.id)] = set()
    coord._report(b, {"brightness": 70}, "ble")  # B's report must not leak into A's bucket
    coord._report(a, {"brightness": 40}, "ble")  # A's report lands in A's own bucket
    assert coord._ble_readback[_mac(a.id)] == {"brightness"}
    assert _mac(b.id) not in coord._ble_readback  # B had no active command; no stray bucket created


async def test_ble_report_doesnt_refresh_network_health(hass: HomeAssistant) -> None:
    _entry, coord = await setup(hass, ble=True)
    ble = FakeBle.instances[0]
    dev = coord.devices[LIGHT]
    dev.last_iot = 0.0  # pretend the network hasn't been heard from in a long time
    ble.report(_mac(LIGHT), {"onOff": 1})
    assert dev.last_iot == 0.0, "a BLE report must not stand in for network last-heard"
    assert dev.transport == "ble" and dev.state["onOff"] == 1
    assert dev.online is True  # still reachable over BLE


def test_fan_base_mac_match_borrows_across_octets() -> None:
    """A fan advertises on its base MAC + 1; _match_wanted must map a +1 advert back to the base even
    when the increment carried into a higher octet (base last octet 0xff -> advert ...:00)."""
    ble = BleClient(None, lambda *_: None)  # type: ignore[arg-type]
    ble.watch([], fan_macs=["AA:BB:CC:DD:AA:FF"])  # base ends ...:AA:FF -> advert carries to ...:AB:00
    assert ble._match_wanted("AA:BB:CC:DD:AB:00") == "AA:BB:CC:DD:AA:FF"
    ble.watch([], fan_macs=["AA:BB:CC:DD:EE:10"])  # the ordinary (no-borrow) case still works
    assert ble._match_wanted("AA:BB:CC:DD:EE:11") == "AA:BB:CC:DD:EE:10"
    # A light (not in the fan set) never gets the +1 tolerance, and an exact address always matches.
    ble.watch(["11:22:33:44:55:10"], fan_macs=[])
    assert ble._match_wanted("11:22:33:44:55:11") is None
    assert ble._match_wanted("11:22:33:44:55:10") == "11:22:33:44:55:10"
