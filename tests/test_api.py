"""The account API, the Platform API's queue, back-off and key rejection, the certificate and MQTT payloads."""

from __future__ import annotations

import asyncio
import base64
import ssl
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pytest_homeassistant_custom_component.test_util.aiohttp import AiohttpClientMocker

from custom_components.govee_connect import api, iot

from .conftest import FIXTURES, Clock

LOGIN = api.APP2 + "/account/rest/account/v2/login"
STATE = api.OPENAPI + "/device/state"
CONTROL = api.OPENAPI + "/device/control"


async def test_login_paths(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    account = api.AccountClient(async_get_clientsession(hass), "cid")
    aioclient_mock.post(LOGIN, json={"status": 454, "message": "need code"})
    with pytest.raises(api.GoveeNeedsCode):
        await account.login("a@b.c", "pw")
    with pytest.raises(api.GoveeBadCode):
        await account.login("a@b.c", "pw", "123456")
    aioclient_mock.clear_requests()
    aioclient_mock.post(LOGIN, json={"status": 200, "client": {"token": "T", "accountId": 42, "topic": "GA/x"}})
    assert await account.login("a@b.c", "pw", "123456") == {"token": "T", "accountId": "42", "topic": "GA/x"}
    body = aioclient_mock.mock_calls[-1][2]
    assert body == {"email": "a@b.c", "password": "pw", "client": "cid", "clientType": "1", "code": "123456"}
    headers = aioclient_mock.mock_calls[-1][3]
    assert headers["clientId"] == "cid" and headers["appVersion"] == api.APP_VERSION
    aioclient_mock.clear_requests()
    aioclient_mock.post(LOGIN, status=401, json={"status": 401})
    with pytest.raises(api.GoveeAuthError):
        await account.login("a@b.c", "bad")


async def test_expired_token_is_200_without_a_list(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    account = api.AccountClient(async_get_clientsession(hass), "cid")
    aioclient_mock.post(api.APP2 + "/device/rest/devices/v1/list", json={"status": 200, "message": "ok"})
    with pytest.raises(api.GoveeTokenExpired):
        await account.devices("T")
    aioclient_mock.clear_requests()
    aioclient_mock.post(
        api.APP2 + "/device/rest/devices/v1/list",
        json={
            "devices": [
                {
                    "device": "AA",
                    "sku": "H6022",
                    "deviceName": "Lamp",
                    "deviceExt": {"deviceSettings": '{"topic": "GD/aa"}', "lastDeviceData": '{"online": false}'},
                }
            ]
        },
    )
    assert await account.devices("T") == [{"id": "AA", "sku": "H6022", "name": "Lamp", "topic": "GD/aa", "online": False}]


async def test_platform_backoff_and_key_rejection(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    clock = Clock(1000)
    p = api.PlatformClient(async_get_clientsession(hass), "  key \n", now=clock)
    assert p.api_key == "key"
    aioclient_mock.post(STATE, status=429, json={})
    with pytest.raises(api.GoveeRateLimited):
        await p.state("H1", "D1")
    assert p.paused and p.pause_left() == 60
    # Reads wait without asking Govee; commands still go.
    calls = aioclient_mock.call_count
    with pytest.raises(api.GoveeRateLimited):
        await p.state("H1", "D1")
    assert aioclient_mock.call_count == calls
    aioclient_mock.post(CONTROL, json={"code": 200}, headers={"X-RateLimit-Remaining": "9000", "API-RateLimit-Remaining": "8"})
    await p.control("H1", "D1", {"instance": "powerSwitch", "value": 1})
    assert not p.paused and p.rate == {"day": "9000", "minute": "8"}, "a success clears the pause"
    # A 401 inside an HTTP 200 body rejects the key, warned once, and holds back commands too.
    aioclient_mock.clear_requests()
    aioclient_mock.post(CONTROL, json={"code": 401, "msg": "invalid key"})
    rejected = []
    p.on_key_rejected = lambda: rejected.append(1)
    with pytest.raises(api.GoveeKeyRejected):
        await p.control("H1", "D1", {})
    with pytest.raises(api.GoveeKeyRejected):
        await p.control("H1", "D1", {})
    assert aioclient_mock.call_count == 1 and rejected == [1] and p.key_rejected
    clock.advance(3601)
    assert not p.key_rejected


async def test_rate_limit_doubles(hass: HomeAssistant, aioclient_mock: AiohttpClientMocker) -> None:
    clock = Clock(1000)
    p = api.PlatformClient(async_get_clientsession(hass), "key", now=clock)
    aioclient_mock.post(STATE, status=429, json={})
    waits = []
    for _ in range(7):
        with pytest.raises(api.GoveeRateLimited):
            await p._request("POST", "/device/state", {}, command=True)
        waits.append(p.pause_left())
        clock.advance(p.pause_left())
    assert waits == [60, 120, 240, 480, 960, 1800, 1800]


async def test_at_most_four_open_commands_first(hass: HomeAssistant) -> None:
    gate = api._Gate(4)
    order: list[str] = []
    for _ in range(4):
        await gate.acquire(1)
    waiting = [asyncio.ensure_future(_take(gate, 1, "read1", order)), asyncio.ensure_future(_take(gate, 1, "read2", order))]
    await asyncio.sleep(0)
    waiting.append(asyncio.ensure_future(_take(gate, 0, "command", order)))
    await asyncio.sleep(0)
    assert gate.waiting == 3 and order == []
    for _ in range(3):
        gate.release()
        await asyncio.sleep(0)
    await asyncio.gather(*waiting)
    assert order == ["command", "read1", "read2"]


async def _take(gate: api._Gate, prio: int, name: str, order: list[str]) -> None:
    await gate.acquire(prio)
    order.append(name)


async def test_same_read_shares_one_request(hass: HomeAssistant) -> None:
    p = api.PlatformClient(async_get_clientsession(hass), "key")
    calls = []

    async def slow(method: str, path: str, body: Any, command: bool) -> Any:
        calls.append(path)
        await asyncio.sleep(0.01)
        return {"payload": {"capabilities": [{"instance": "powerSwitch", "state": {"value": 1}}]}}

    p._request = slow  # type: ignore[method-assign]
    a, b = await asyncio.gather(p.state("H", "D"), p.state("H", "D"))
    assert a == b and calls == ["/device/state"]
    await p.state("H", "D")
    assert len(calls) == 2, "only reads waiting together are shared"


def test_p12_to_pem_and_tls_context() -> None:
    p12 = base64.b64encode((FIXTURES / "test.p12").read_bytes()).decode()
    cert, key = iot.pem_from_p12(p12, "test-pass-1")
    assert cert.startswith("-----BEGIN CERTIFICATE-----") and key.startswith("-----BEGIN PRIVATE KEY-----")
    ctx = iot.tls_context({"p12": p12, "p12_pass": "test-pass-1"})
    assert isinstance(ctx, ssl.SSLContext) and ctx.minimum_version == ssl.TLSVersion.TLSv1_2
    with pytest.raises(ValueError):
        iot.pem_from_p12(p12, "wrong")


def test_mqtt_payload_with_bad_bytes() -> None:
    assert iot.mqtt_json(b'{"msg": {"device": "A"}}') == {"msg": {"device": "A"}}
    # H6117 sends bytes that aren't UTF-8 (lasswellt #98).
    assert iot.mqtt_json(b'{"msg": {"device": "A", "sku": "H61\xff\x0117"}}') == {"msg": {"device": "A", "sku": "H6117"}}
    assert iot.mqtt_json(b"not json") is None and iot.mqtt_json(b"") is None


def test_iot_dispatch_unwraps_msg() -> None:
    got: list[dict[str, Any]] = []
    client = iot.IotClient("e", "c", "t", ssl.create_default_context(), got.append, lambda up: None)
    client._dispatch(b'{"msg": {"device": "A", "state": {"onOff": 1}}}')
    client._dispatch(b'{"device": "B"}')
    client._dispatch(b'{"msg": {"nodevice": 1}}')
    assert [g["device"] for g in got] == ["A", "B"]


def test_lan_parses_scan_and_status() -> None:
    from custom_components.govee_connect.lan import LanClient

    found: list[tuple] = []
    status: list[tuple] = []
    lan = LanClient(lambda *a: found.append(a), lambda *a: status.append(a))
    lan.received(b'{"msg":{"cmd":"scan","data":{"account_topic":"reserve"}}}', "10.0.0.1")
    lan.received(b'{"msg":{"cmd":"scan","data":{"device":"AA","ip":"10.0.0.5","sku":"H6022"}}}', "10.0.0.5")
    lan.received(b'{"msg":{"cmd":"devStatus","data":{"onOff":1,"brightness":40}}}', "10.0.0.5")
    lan.received(b"garbage", "10.0.0.5")
    assert found == [("AA", "10.0.0.5", "H6022")]
    assert status == [("10.0.0.5", {"onOff": 1, "brightness": 40})]



async def test_iot_reconnects_with_backoff() -> None:
    """A refused connection is retried, waiting 5 s, then 10, 20... (never crashing the loop)."""
    import contextlib
    from unittest.mock import patch

    waits: list[float] = []
    states: list[bool] = []
    client = iot.IotClient("127.0.0.1", "c", "t", ssl.create_default_context(), lambda d: None, states.append)
    real_sleep = asyncio.sleep

    class Refused:
        def __init__(self, **kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> None:
            raise OSError("connection refused")

        async def __aexit__(self, *a: Any) -> None:
            return None

    async def fake_sleep(s: float) -> None:
        waits.append(s)
        if len(waits) >= 4:
            raise asyncio.CancelledError
        await real_sleep(0)

    with patch("custom_components.govee_connect.iot.aiomqtt.Client", Refused), patch("custom_components.govee_connect.iot.asyncio.sleep", fake_sleep):
        client.start()
        with contextlib.suppress(asyncio.CancelledError):
            await client._task  # type: ignore[misc]
    assert waits == [5, 10, 20, 40] and client.failures == 4 and states == []
    assert client.last_error == "OSError: connection refused"
