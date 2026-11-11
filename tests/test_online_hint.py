"""Lever 2: Govee's own online flag from the account list (lastDeviceData.online).

It seeds each device's health for free, so devices Govee reports as offline aren't read over
the rate-limited Platform API. A live MQTT/LAN report still wins (health_of weighs the hint last).
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from .conftest import FAN, LAN_LIGHT, LIGHT, FakeAccount, FakeIot, FakePlatform, setup


def _set_online(account: FakeAccount, device: str, value: bool | None) -> None:
    for d in account.devices_list:
        if d["id"] == device:
            d["online"] = value


async def test_account_offline_flag_skips_the_api_poll(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    account = FakeAccount.instances[-1]
    platform = FakePlatform.instances[0]

    _set_online(account, LIGHT, False)
    await coordinator.async_discover()
    await hass.async_block_till_done()
    assert coordinator.devices[LIGHT].online is False, "the account's offline flag seeds health"

    platform.reads.clear()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert LIGHT not in platform.reads, "the offline device isn't read over the API"
    assert LAN_LIGHT in platform.reads and FAN in platform.reads, "the others are still polled"


async def test_account_online_flag_seeds_online(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    account = FakeAccount.instances[-1]
    platform = FakePlatform.instances[0]

    _set_online(account, LIGHT, True)
    await coordinator.async_discover()
    await hass.async_block_till_done()
    assert coordinator.devices[LIGHT].online is True

    platform.reads.clear()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert LIGHT in platform.reads, "an online device is still polled"


async def test_a_live_report_outweighs_a_stale_offline_flag(hass: HomeAssistant, fakes: None) -> None:
    _, coordinator = await setup(hass)
    account = FakeAccount.instances[-1]
    iot = FakeIot.instances[0]

    # The device is reporting over MQTT right now...
    iot.report(LIGHT, {"onOff": 1})
    await hass.async_block_till_done()
    assert coordinator.devices[LIGHT].online is True

    # ...so a later discovery whose account list still says "offline" must not mark it down.
    _set_online(account, LIGHT, False)
    await coordinator.async_discover()
    await hass.async_block_till_done()
    assert coordinator.devices[LIGHT].online is True, "a fresh live report wins over the account flag"
