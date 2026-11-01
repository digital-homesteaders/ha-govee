"""Regression tests for the 2026-11-01 deep review's findings (numbered as in the review)."""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.govee_connect.api import GoveeApiError, GoveeTokenExpired
from custom_components.govee_connect.const import CONFIRM_TIMEOUT_S, DISCOVERY_MAX_AGE_S

from .conftest import FAN, LAN_LIGHT, LIGHT, Clock, FakeAccount, FakeIot, FakeLan, FakePlatform, fire, setup

AURA = "light.aura"
LYRA = "light.lyra"


async def call(hass: HomeAssistant, domain: str, service: str, entity: str, **data: Any) -> None:
    await hass.services.async_call(domain, service, {"entity_id": entity, **data}, blocking=True)
    await hass.async_block_till_done()


def clocked(coordinator: Any) -> Clock:
    clock = Clock(time.time())
    coordinator._now = clock
    return clock


async def test_1_fan_power_report_reads_the_api_once_and_never_asks_mqtt(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    iot = FakeIot.instances[0]
    platform = FakePlatform.instances[0]
    platform.states[FAN] = [{"instance": "powerSwitch", "state": {"value": 1}}]
    reads = platform.reads.count(FAN)
    iot.report(FAN, {"onOff": 1})
    queries = len(iot.queries)
    assert fire(coordinator, f"fan {FAN}")
    await hass.async_block_till_done()
    assert platform.reads.count(FAN) == reads + 1 and len(iot.queries) == queries, "the read asks the API only"
    # The same power again (a status answer) doesn't read again: no loop.
    iot.report(FAN, {"onOff": 1})
    assert f"fan {FAN}" not in coordinator._timers
    iot.report(FAN, {"onOff": 0})
    assert f"fan {FAN}" in coordinator._timers


async def test_2_reauth_reloads_once(hass: HomeAssistant, fakes: None) -> None:
    entry, _ = await setup(hass)
    with patch.object(hass.config_entries, "async_reload", wraps=hass.config_entries.async_reload) as reload:
        result = await entry.start_reauth_flow(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "new"})
        await hass.async_block_till_done()
    assert result["reason"] == "reauth_successful" and reload.call_count == 1


async def test_3_a_failed_api_list_keeps_the_kind_it_gave_before(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    account = FakeAccount.instances[-1]
    platform = FakePlatform.instances[0]
    # An appliance-looking SKU the API calls a light.
    account.devices_list.append({"id": "OUT", "sku": "H7131", "name": "Porch", "topic": "GD/out"})
    platform.api.append({"sku": "H7131", "device": "OUT", "type": "devices.types.light", "capabilities": []})
    await coordinator.async_discover()
    assert coordinator.devices["OUT"].kind == "light"
    platform.fail["devices"] = GoveeApiError("busy", 429)
    await coordinator.async_discover()
    assert "OUT" in coordinator.devices and coordinator.devices["OUT"].kind == "light"


async def test_5_lan_addresses_follow_the_scans(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    lan = FakeLan.instances[0]
    lan.on_found(LAN_LIGHT, "10.0.0.7", "H6072")
    lan.on_found(LIGHT, "10.0.0.9", "H6052")
    await call(hass, "light", "turn_on", LYRA)  # caches .7 -> Lyra
    # The router swaps them.
    lan.on_found(LAN_LIGHT, "10.0.0.9", "H6072")
    lan.on_found(LIGHT, "10.0.0.7", "H6052")
    lan.on_status("10.0.0.7", {"onOff": 0, "brightness": 11})
    await hass.async_block_till_done()
    assert coordinator.devices[LIGHT].state["brightness"] == 11
    assert coordinator.devices[LAN_LIGHT].state.get("brightness") != 11


async def test_6_warns_beside_govee_light_local(hass: HomeAssistant, fakes: None) -> None:
    from pytest_homeassistant_custom_component.common import MockConfigEntry

    MockConfigEntry(domain="govee_light_local").add_to_hass(hass)
    with patch("custom_components.govee_connect.coordinator._LOGGER") as log:
        await setup(hass)
    assert any("also listens on UDP port 4002" in str(c.args[0]) for c in log.warning.call_args_list)


async def test_7_a_failed_send_puts_the_state_back(hass: HomeAssistant, fakes: None) -> None:
    await setup(hass, api_key="")
    FakeIot.instances[0].connected = False
    try:
        await call(hass, "light", "turn_on", AURA)
    except HomeAssistantError as err:
        assert "needs the Govee API key" in str(err)
    else:
        raise AssertionError("expected an error")
    assert hass.states.get(AURA).state != "on"


async def test_8_a_publish_that_never_went_out_isnt_a_miss(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    iot = FakeIot.instances[0]
    platform = FakePlatform.instances[0]
    iot.publish_fails = True
    for _ in range(3):
        await call(hass, "light", "turn_off", AURA)
    assert not coordinator.api_only(coordinator.devices[LIGHT])
    assert [c[1]["instance"] for c in platform.controls] == ["powerSwitch"] * 3, "each went over the API instead"


async def test_9_colour_temperature_replaces_a_waiting_colour(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    iot = FakeIot.instances[0]
    await call(hass, "light", "turn_on", AURA, hs_color=(0, 100))
    await call(hass, "light", "turn_on", AURA, color_temp_kelvin=3000)
    dev = coordinator.devices[LIGHT]
    assert [list(e["expect"]) for e in dev.pending if e["cmd"] == "colorwc"] == [["colorTemInKelvin"]]
    iot.report(LIGHT, {"onOff": 1, "color": {"r": 0, "g": 0, "b": 0}, "colorTemInKelvin": 3000})
    clock.advance(CONFIRM_TIMEOUT_S + 1)
    fire(coordinator, "check_pending")
    await hass.async_block_till_done()
    assert all(c[1]["instance"] != "colorRgb" for c in FakePlatform.instances[0].controls)
    # And an old colour entry handed back is dropped as superseded.
    assert coordinator._superseded(dev, {"expect": {"color": {"r": 255, "g": 0, "b": 0}}, "cmd": "colorwc"})


async def test_10_a_newer_api_command_wins_over_an_older_waiting_one(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    iot = FakeIot.instances[0]
    platform = FakePlatform.instances[0]
    await call(hass, "light", "turn_on", AURA, brightness_pct=50)
    iot.connected = False
    await call(hass, "light", "turn_on", AURA, brightness_pct=80)
    assert platform.controls[-1][1] == {"type": "devices.capabilities.range", "instance": "brightness", "value": 80}
    clock.advance(CONFIRM_TIMEOUT_S + 1)
    fire(coordinator, "check_pending")
    await hass.async_block_till_done()
    assert [c[1]["value"] for c in platform.controls if c[1]["instance"] == "brightness"] == [80]


async def test_11_status_query_survives_rediscovery(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    iot = FakeIot.instances[0]
    iot.on_query = lambda: coordinator.devices.pop(FAN, None)
    await coordinator._status_query_all()


async def test_12_a_failed_library_isnt_fetched_on_every_scan(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    account = FakeAccount.instances[-1]
    account.library_fails = True
    lan = FakeLan.instances[0]
    for _ in range(3):
        lan.on_found(LAN_LIGHT, "10.0.0.7", "H6072")
        await hass.async_block_till_done()
    assert account.library_calls == ["H6072"]


async def test_13_an_odd_value_doesnt_fail_the_poll(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    FakePlatform.instances[0].states[FAN] = [{"instance": "powerSwitch", "state": {"value": "on"}}]
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert hass.states.get(AURA).state != "unavailable"


async def test_14_nothing_is_scheduled_after_unload(hass: HomeAssistant, fakes: None) -> None:
    entry, coordinator = await setup(hass)
    await hass.config_entries.async_unload(entry.entry_id)
    coordinator._later("late", 1, lambda: None)
    assert coordinator._timers == {}


async def test_15_no_scene_reload_when_the_token_has_expired(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    clock = clocked(coordinator)
    platform = FakePlatform.instances[0]
    reads = len(platform.scene_reads)
    clock.advance(DISCOVERY_MAX_AGE_S + 1)
    FakeAccount.instances[-1].fail["devices"] = GoveeTokenExpired("expired")
    await coordinator._hourly()
    await hass.async_block_till_done()
    assert coordinator.needs_sign_in and len(platform.scene_reads) == reads
