"""The periodic free status refresh (`_status_query_all`) is LAN-first, like command routing.

A device with a usable LAN address is refreshed over the LAN (lowest latency, works with no
internet); everything else goes over the live MQTT link. This keeps the Platform API poll to the
devices that can't be read any other way, and keeps state flowing when the cloud is down.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from .conftest import FAN, LAN_LIGHT, LIGHT, FakeIot, FakeLan, setup


async def _find_lan(hass: HomeAssistant, lan: FakeLan) -> None:
    lan.on_found(LAN_LIGHT, "10.0.0.7", "H6072")
    await hass.async_block_till_done()


async def test_refresh_prefers_the_lan(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    lan, iot = FakeLan.instances[0], FakeIot.instances[0]
    await _find_lan(hass, lan)

    lan.queries.clear()
    iot.queries.clear()
    await coordinator._status_query_all()

    assert "10.0.0.7" in lan.queries, "the LAN light is refreshed over the LAN"
    assert "GD/lyra" not in iot.queries, "and not also over the cloud"
    assert {"GD/light", "GD/fan"} <= set(iot.queries), "cloud-only devices still go over MQTT"


async def test_refresh_keeps_lan_devices_live_when_the_cloud_is_down(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    lan, iot = FakeLan.instances[0], FakeIot.instances[0]
    await _find_lan(hass, lan)

    iot.connected = False  # the MQTT connection has dropped
    lan.queries.clear()
    iot.queries.clear()
    await coordinator._status_query_all()

    assert "10.0.0.7" in lan.queries, "LAN devices still refresh with no cloud"
    assert iot.queries == [], "nothing is attempted over the dead MQTT link"


async def test_refresh_uses_mqtt_until_a_lan_address_is_known(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    iot = FakeIot.instances[0]

    iot.queries.clear()
    await coordinator._status_query_all()
    # No LAN scan answer yet, so the LAN light is still read over MQTT.
    assert {"GD/light", "GD/fan", "GD/lyra"} <= set(iot.queries)
    assert LIGHT and FAN  # names used for clarity
