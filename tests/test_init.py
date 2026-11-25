"""The account end to end with faked Govee transports: discovery, entities, routing, confirmation,
fall-back, health, scenes over the LAN and mode learning (the flows hubitat-govee's DriverFlowTest covers)."""

from __future__ import annotations

import time
from typing import Any

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from custom_components.govee_connect import ble_codec, scenes
from custom_components.govee_connect.const import CONFIRM_TIMEOUT_S, DOMAIN, LAN_STALE_S, PROBE_WAIT_S
from custom_components.govee_connect.coordinator import GoveeCoordinator
from custom_components.govee_connect.diagnostics import async_get_config_entry_diagnostics

from .conftest import (
    FAN,
    LAN_LIGHT,
    LIBRARY_H6072,
    LIGHT,
    Clock,
    FakeAccount,
    FakeBle,
    FakeIot,
    FakeLan,
    FakePlatform,
    fire,
    setup,
)

AURA = "light.aura"
LYRA = "light.lyra"
FAN_ENTITY = "fan.floor_fan"


async def call(hass: HomeAssistant, domain: str, service: str, entity: str, **data: Any) -> None:
    await hass.services.async_call(domain, service, {"entity_id": entity, **data}, blocking=True)
    await hass.async_block_till_done()


def clocked(coordinator: GoveeCoordinator) -> Clock:
    clock = Clock(time.time())
    coordinator._now = clock
    return clock


async def test_setup_entities(hass: HomeAssistant, fakes: None) -> None:
    entry, coordinator = await setup(hass)
    assert set(coordinator.devices) == {LIGHT, FAN, LAN_LIGHT}
    assert coordinator.unsupported == ["Thermometer (H5179)"]
    iot = FakeIot.instances[0]
    assert iot.client_id == f"AP/4242/{entry.data['client_id']}" and iot.account_topic == "GA/account"
    aura = hass.states.get(AURA)
    assert aura is not None
    assert aura.attributes["effect_list"] == ["Sunrise", "Forest", "Forest (2)", "DIY: Mine"]
    assert aura.attributes["min_color_temp_kelvin"] == 2000 and aura.attributes["max_color_temp_kelvin"] == 9000
    fan = hass.states.get(FAN_ENTITY)
    assert fan is not None and fan.attributes["preset_modes"] == ["Custom", "Auto", "Sleep", "Nature", "Turbo"]
    assert hass.states.get("binary_sensor.govee_account_live_connection").state == "on"
    assert hass.states.get("sensor.govee_account_api_requests_left_today").state == "9990"
    # The first MQTT session asks every device for its state.
    assert set(iot.queries) >= {"GD/light", "GD/fan", "GD/lyra"}
    assert er.async_get(hass).async_get(AURA).unique_id == f"{LIGHT}_light"


async def test_mqtt_command_confirmed(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    iot = FakeIot.instances[0]
    await call(hass, "light", "turn_on", AURA, brightness_pct=40)
    assert iot.commands[-2:] == [("GD/light", "turn", {"val": 1}), ("GD/light", "brightness", {"val": 40})]
    state = hass.states.get(AURA)
    assert state.state == "on" and state.attributes["brightness"] == 102, "shown at once"
    iot.report(LIGHT, {"onOff": 1, "brightness": 40})
    assert coordinator.devices[LIGHT].pending == []
    assert hass.states.get("sensor.aura_transport").state == "cloud-live"
    assert FakePlatform.instances[0].controls == []


async def test_mqtt_unconfirmed_goes_to_the_api_then_api_only(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    platform = FakePlatform.instances[0]
    iot = FakeIot.instances[0]
    dev = coordinator.devices[LIGHT]
    for n in (1, 2):
        await call(hass, "light", "turn_off", AURA)
        # A report that still shows the light on doesn't flick the switch back while it waits.
        iot.report(LIGHT, {"onOff": 1, "brightness": 40})
        assert hass.states.get(AURA).state == "off"
        clock.advance(CONFIRM_TIMEOUT_S + 0.5)
        fire(coordinator, "check_pending")
        await hass.async_block_till_done()
        assert platform.controls[-1] == (LIGHT, {"type": "devices.capabilities.on_off", "instance": "powerSwitch", "value": 0})
        assert len(platform.controls) == n
    assert coordinator.api_only(dev), "two misses in a row: the API for its commands"
    sent = len(iot.commands)
    await call(hass, "light", "turn_on", AURA)
    assert len(iot.commands) == sent and platform.controls[-1][1]["value"] == 1
    assert coordinator.command_route(dev) == "api"


async def test_confirm_query_answer_fails_fast(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    iot = FakeIot.instances[0]
    await call(hass, "light", "turn_on", AURA, brightness_pct=70)
    fire(coordinator, "confirm_query")
    await hass.async_block_till_done()
    assert iot.queries[-1] == "GD/light"
    clock.advance(0.5)
    iot.report(LIGHT, {"onOff": 1, "brightness": 20})
    await hass.async_block_till_done()
    assert FakePlatform.instances[0].controls[-1][1]["instance"] == "brightness", "the answer to our query still disagrees"


async def test_superseded_command_isnt_resent(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    await call(hass, "light", "turn_on", AURA, brightness_pct=30)
    dev = coordinator.devices[LIGHT]
    old = next(e for e in dev.pending if "brightness" in e["expect"])
    await call(hass, "light", "turn_on", AURA, brightness_pct=60)
    clock.advance(CONFIRM_TIMEOUT_S + 1)
    coordinator._give_up(dev, [old])
    await hass.async_block_till_done()
    assert all(c[1].get("value") != 30 for c in FakePlatform.instances[0].controls)


async def test_lan_control_and_fallback(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    lan = FakeLan.instances[0]
    iot = FakeIot.instances[0]
    lan.on_found(LAN_LIGHT, "10.0.0.7", "H6072")
    await hass.async_block_till_done()
    dev = coordinator.devices[LAN_LIGHT]
    assert coordinator.command_route(dev) == "lan"
    await call(hass, "light", "turn_on", LYRA, color_temp_kelvin=3000)
    assert lan.commands[-2:] == [("10.0.0.7", "turn", {"value": 1}), ("10.0.0.7", "colorwc", {"color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 3000})]
    fire(coordinator, "lan_confirm")
    assert lan.queries[-1] == "10.0.0.7"
    lan.on_status("10.0.0.7", {"onOff": 1, "brightness": 50, "color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 3000})
    await hass.async_block_till_done()
    assert dev.pending == [] and hass.states.get("sensor.lyra_transport").state == "local"
    assert hass.states.get(LYRA).attributes["color_temp_kelvin"] == 3000
    # Two unconfirmed LAN commands in a row: the cloud for an hour.
    sent = len(iot.commands)
    for _ in range(2):
        await call(hass, "light", "turn_off", LYRA)
        clock.advance(3)
        fire(coordinator, "check_pending")
        await hass.async_block_till_done()
    assert [c[1] for c in iot.commands[sent:]] == ["turn", "turn"], "each miss went over MQTT"
    assert coordinator.command_route(dev) == "iot"


async def test_lan_rereads_a_fading_light_then_resends(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clocked(coordinator)
    lan = FakeLan.instances[0]
    lan.on_found(LAN_LIGHT, "10.0.0.7", "H6072")
    await hass.async_block_till_done()
    await call(hass, "light", "turn_on", LYRA, brightness_pct=80)
    sent = len(lan.commands)
    for _ in range(3):
        fire(coordinator, "lan_confirm")
        lan.on_status("10.0.0.7", {"onOff": 1, "brightness": 30})
    assert lan.commands[sent:] == [("10.0.0.7", "brightness", {"value": 80})], "resent once over the LAN"
    assert coordinator.devices[LAN_LIGHT].pending, "still waiting for the resend"


async def test_scene_over_the_lan(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    lan = FakeLan.instances[0]
    platform = FakePlatform.instances[0]
    lan.on_found(LAN_LIGHT, "10.0.0.7", "H6072")
    await hass.async_block_till_done()
    assert FakeAccount.instances[-1].library_calls == ["H6072"]
    await call(hass, "light", "turn_on", LYRA, effect="Sunrise")
    frames = next(c[2]["command"] for c in lan.commands if c[1] == "ptReal")
    lib = scenes.scene_library(LIBRARY_H6072)
    assert frames == scenes.lan_scene_frames("H6072", lib["p"]["1681"])
    assert platform.controls == [], "Govee's own scene ran locally"
    state = hass.states.get(LYRA)
    assert state.attributes["effect"] == "Sunrise" and state.attributes["scene"] == "Sunrise"
    # DIY scenes and scenes missing from the library use the API.
    await call(hass, "light", "turn_on", LYRA, effect="DIY: Mine")
    assert platform.controls[-1][1] == {"type": "devices.capabilities.dynamic_scene", "instance": "diyScene", "value": 8455}
    await call(hass, DOMAIN, "set_scene", LYRA, name="forest")
    assert platform.controls[-1][1]["value"] == {"paramId": 999999, "id": 999999}


async def test_scene_services_cycle(hass: HomeAssistant, fakes: None) -> None:
    await setup(hass)
    platform = FakePlatform.instances[0]
    await call(hass, DOMAIN, "next_scene", AURA, scenes=["mine", "sunrise"])
    await call(hass, DOMAIN, "next_scene", AURA, scenes=["mine", "sunrise"])
    await call(hass, DOMAIN, "next_scene", AURA, scenes=["mine", "sunrise"])
    assert [c[1]["instance"] for c in platform.controls] == ["diyScene", "lightScene", "diyScene"]
    await call(hass, DOMAIN, "previous_scene", AURA)
    assert hass.states.get(AURA).attributes["effect"] == "Forest (2)"
    try:
        await call(hass, DOMAIN, "set_scene", AURA, name="nothing like it")
    except HomeAssistantError as err:
        assert "no scene called" in str(err)
    else:
        raise AssertionError("expected an error")


async def test_set_segment_service(hass: HomeAssistant, fakes: None) -> None:
    await setup(hass)
    platform = FakePlatform.instances[0]
    # A colour write: labels 1 and 3 translate to device indices 0 and 2; RGB packed into one int.
    await call(hass, DOMAIN, "set_segment", AURA, segments=[1, 3], rgb_color=[255, 128, 0])
    assert platform.controls[-1][1] == {
        "type": "devices.capabilities.segment_color_setting",
        "instance": "segmentedColorRgb",
        "value": {"segment": [0, 2], "rgb": 0xFF8000},
    }
    # A brightness write on its own.
    await call(hass, DOMAIN, "set_segment", AURA, segments=[5], brightness=50)
    assert platform.controls[-1][1]["instance"] == "segmentedBrightness"
    assert platform.controls[-1][1]["value"] == {"segment": [4], "brightness": 50}
    # Both together: brightness before colour, as the Govee app sends them.
    before = len(platform.controls)
    await call(hass, DOMAIN, "set_segment", AURA, segments=[2], rgb_color=[1, 2, 3], brightness=75)
    assert [c[1]["instance"] for c in platform.controls[before:]] == ["segmentedBrightness", "segmentedColorRgb"]
    # Out-of-range label is the user's mistake and raises cleanly.
    try:
        await call(hass, DOMAIN, "set_segment", AURA, segments=[99], rgb_color=[1, 1, 1])
    except HomeAssistantError as err:
        assert "between 1 and 15" in str(err)
    else:
        raise AssertionError("expected an error")


async def test_set_segment_without_caps(hass: HomeAssistant, fakes: None) -> None:
    # A device with no segmented capability errors cleanly. Strip Aura's caps so the service checks hit.
    _, coordinator = await setup(hass)
    coordinator.devices[LIGHT].caps = {**coordinator.devices[LIGHT].caps, "segments": None, "instances": []}
    try:
        await call(hass, DOMAIN, "set_segment", AURA, segments=[1], rgb_color=[1, 1, 1])
    except HomeAssistantError as err:
        assert "no addressable segments" in str(err)
    else:
        raise AssertionError("expected an error")


async def test_mode_learning(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    iot = FakeIot.instances[0]
    await call(hass, "light", "turn_on", AURA, hs_color=(120, 100))
    clock.advance(2)
    iot.report(LIGHT, {"onOff": 1, "color": {"r": 0, "g": 255, "b": 0}, "colorTemInKelvin": 0, "mode": 5})
    await call(hass, "light", "turn_on", AURA, effect="Sunrise")
    clock.advance(2)
    iot.report(LIGHT, {"onOff": 1, "mode": 8})
    assert coordinator._saved("modes")[LIGHT] == {"plain": ["5"], "scene": ["8"]}
    # A colour picked in the Govee app ends the scene.
    clock.advance(60)
    iot.report(LIGHT, {"onOff": 1, "color": {"r": 255, "g": 0, "b": 0}, "colorTemInKelvin": 0, "mode": 5})
    state = hass.states.get(AURA)
    assert state.attributes["effect"] == "off" and "scene" not in state.attributes and state.attributes["hs_color"] == (0.0, 100.0)
    # A scene started in the Govee app: running, but which one isn't known.
    iot.report(LIGHT, {"onOff": 1, "mode": 8})
    state = hass.states.get(AURA)
    assert state.attributes["scene"] == "unknown" and state.attributes["effect"] is None


async def test_fan(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    platform = FakePlatform.instances[0]
    iot = FakeIot.instances[0]
    await call(hass, "fan", "set_percentage", FAN_ENTITY, percentage=50)
    assert platform.controls[-1] == (FAN, {"type": "devices.capabilities.work_mode", "instance": "workMode", "value": {"workMode": 1, "modeValue": 4}})
    assert hass.states.get(FAN_ENTITY).attributes["percentage"] == 50
    await call(hass, "fan", "set_preset_mode", FAN_ENTITY, preset_mode="Turbo")
    assert platform.controls[-1][1]["value"] == {"workMode": 7, "modeValue": 0}
    assert hass.states.get(FAN_ENTITY).attributes["preset_mode"] == "Turbo"
    await call(hass, "fan", "oscillate", FAN_ENTITY, oscillating=True)
    assert platform.controls[-1][1] == {"type": "devices.capabilities.toggle", "instance": "oscillationToggle", "value": 1}
    # Power goes live; a live power report reads speed and mode from the API.
    await call(hass, "fan", "turn_off", FAN_ENTITY)
    assert iot.commands[-1] == ("GD/fan", "turn", {"val": 0})
    iot.report(FAN, {"onOff": 0})
    platform.states[FAN] = [{"instance": "powerSwitch", "state": {"value": 1}}, {"instance": "workMode", "state": {"value": {"workMode": 1, "modeValue": 8}}}]
    iot.report(FAN, {"onOff": 1})
    assert fire(coordinator, f"fan {FAN}")
    await hass.async_block_till_done()
    assert hass.states.get(FAN_ENTITY).attributes["percentage"] == 100


async def test_health_offline_until_heard(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    lan = FakeLan.instances[0]
    lan.on_found(LAN_LIGHT, "10.0.0.7", "H6072")
    lan.on_found("OTHER", "10.0.0.9", "H6022")  # another device keeps answering scans
    await hass.async_block_till_done()
    coordinator._health_from = clock() - LAN_STALE_S - 1
    clock.advance(LAN_STALE_S + 1)
    lan.on_found("OTHER", "10.0.0.9", "H6022")
    coordinator.check_health()
    assert "10.0.0.7" in lan.queries
    clock.advance(PROBE_WAIT_S + 2)
    fire(coordinator, "judge_health")
    await hass.async_block_till_done()
    assert hass.states.get(LYRA).state == "unavailable"
    assert LAN_LIGHT in coordinator._saved("silent_since")
    # Govee's cloud flag saying online doesn't bring it back; hearing from it does.
    assert coordinator.health_of(coordinator.devices[LAN_LIGHT], True) is False
    lan.on_status("10.0.0.7", {"onOff": 1})
    await hass.async_block_till_done()
    assert hass.states.get(LYRA).state == "on" and LAN_LIGHT not in coordinator._saved("silent_since")


async def test_govee_offline_flag_wins(hass: HomeAssistant, fakes: None) -> None:
    await setup(hass)
    FakeIot.instances[0].report(LIGHT, {"connected": "false"})
    await hass.async_block_till_done()
    assert hass.states.get(AURA).state == "unavailable"


async def test_flash_refused_over_the_api(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    FakeIot.instances[0].connected = False
    try:
        await call(hass, "light", "turn_on", AURA, flash="short")
    except HomeAssistantError as err:
        assert "can't flash" in str(err)
    else:
        raise AssertionError("expected an error")


async def test_no_api_key(hass: HomeAssistant, fakes: None) -> None:
    await setup(hass, api_key="")
    assert FakePlatform.instances == []
    assert "effect_list" not in hass.states.get(AURA).attributes
    fan = hass.states.get(FAN_ENTITY)
    assert fan.attributes["supported_features"] & 1 == 0, "no speeds without the API's capabilities"
    try:
        await call(hass, "fan", "set_preset_mode", FAN_ENTITY, preset_mode="Auto")
    except Exception as err:  # noqa: BLE001 - HA validates preset modes first
        assert "preset" in str(err).lower() or "api key" in str(err).lower()
    assert hass.states.get("sensor.govee_account_api_requests_left_today") is None


async def test_expired_token_asks_to_sign_in_again(hass: HomeAssistant, fakes: None) -> None:
    entry, coordinator = await setup(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    FakeAccount.instances.clear()

    original = FakeAccount.__init__

    def expired(self: FakeAccount, *a: Any) -> None:
        original(self, *a)
        self.expired = True

    FakeAccount.__init__ = expired  # type: ignore[method-assign]
    try:
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    finally:
        FakeAccount.__init__ = original  # type: ignore[method-assign]
    assert entry.runtime_data.needs_sign_in
    assert len(entry.runtime_data.devices) == 3, "devices found before keep working"
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert any(f["context"]["source"] == SOURCE_REAUTH for f in flows)


async def test_diagnostics_redacted(hass: HomeAssistant, fakes: None) -> None:
    entry, _ = await setup(hass)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    text = str(diag)
    for secret in ("owner@example.com", "tok-123", "GA/account", entry.data["client_id"], "'K'"):
        assert secret not in text
    assert diag["account"]["live"]["connected"] is True and len(diag["account"]["devices"]) == 3


async def test_diagnostics_reports_each_transport_status(hass: HomeAssistant, fakes: None) -> None:
    # Diagnostics give every device a per-transport status: LAN (only once it's answered a scan),
    # Bluetooth, the live cloud link and the cloud API.
    entry, coord = await setup(hass, ble=True)
    dev = coord.devices[LAN_LIGHT]
    coord._saved("lan")[dev.id] = {"ip": "192.0.2.9", "at": coord._now()}  # LAN-reachable
    FakeBle.instances[0].in_range.add(ble_codec.mac_of(dev.id))  # in BLE range
    diag = await async_get_config_entry_diagnostics(hass, entry)
    tr = diag["account"]["devices"][dev.short_id]["transports"]
    assert set(tr) == {"lan", "ble", "cloud_live", "cloud_api"}
    assert tr == {"lan": "ready", "ble": "ready", "cloud_live": "ready", "cloud_api": "ready"}
    # A device that's never answered a LAN scan and isn't in BLE range reports that, not a false "ready".
    other = diag["account"]["devices"][coord.devices[LIGHT].short_id]["transports"]
    assert other["lan"] == "unsupported" and other["ble"] == "out of range"


async def test_unload(hass: HomeAssistant, fakes: None) -> None:
    entry, _ = await setup(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert FakeIot.instances[0].connected is False and FakeLan.instances[0].running is False

