"""Fakes for Govee's account API, Platform API, MQTT session and LAN, fed from tests/fixtures."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.govee_connect import ble as _ble  # noqa: F401  (imported so patch targets resolve)
from custom_components.govee_connect import mapping
from custom_components.govee_connect.api import (
    GoveeApiError,
    GoveeKeyRejected,
    GoveeNeedsCode,
    GoveeTokenExpired,
)
from custom_components.govee_connect.const import DOMAIN
from custom_components.govee_connect.coordinator import GoveeCoordinator

FIXTURES = Path(__file__).parent / "fixtures"
EMAIL = "owner@example.com"
TOKEN = "tok-123"
LIGHT = "AA:BB:CC:DD:EE:FF:60:52"  # H6052, the API fixture's light
FAN = "AA:BB:CC:DD:EE:FF:71:11"  # H7111
LAN_LIGHT = "AA:BB:CC:DD:EE:FF:60:72"  # H6072, on the LAN
API_DEVICES = json.loads((FIXTURES / "api-devices.json").read_text())
LIBRARY_H6072 = json.loads((FIXTURES / "scene-library-h6072.json").read_text())["data"]["categories"]


def fixture(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Load custom_components/ in every test."""


class FakeAccount:
    instances: list[FakeAccount] = []

    def __init__(self, session: Any = None, client_id: str = "") -> None:
        self.client_id = client_id
        self.devices_list = [
            {"id": LIGHT, "sku": "H6052", "name": "Aura", "topic": "GD/light", "online": None},
            {"id": FAN, "sku": "H7111", "name": "Floor Fan", "topic": "GD/fan", "online": None},
            {"id": LAN_LIGHT, "sku": "H6072", "name": "Lyra", "topic": "GD/lyra", "online": None},
            {"id": "11:22", "sku": "H5179", "name": "Thermometer", "topic": None, "online": None},
        ]
        self.needs_code = False
        self.codes: list[str | None] = []
        self.expired = False
        self.fail: dict[str, BaseException] = {}
        self.library_calls: list[str] = []
        self.library_fails = False
        FakeAccount.instances.append(self)

    def _maybe(self, name: str) -> None:
        if name in self.fail:
            raise self.fail[name]

    async def login(self, email: str, password: str, code: str | None = None) -> dict[str, Any]:
        self._maybe("login")
        self.codes.append(code)
        if self.needs_code and not code:
            raise GoveeNeedsCode("code")
        return {"token": TOKEN, "accountId": "4242", "topic": "GA/account"}

    async def request_code(self, email: str) -> None:
        self._maybe("request_code")

    async def iot_key(self, token: str) -> dict[str, Any]:
        self._maybe("iot_key")
        return {"endpoint": "x-ats.iot.us-east-1.amazonaws.com", "p12": None, "p12_pass": "", "cert_pem": "C", "key_pem": "K"}

    async def devices(self, token: str) -> list[dict[str, Any]]:
        self._maybe("devices")
        if self.expired:
            raise GoveeTokenExpired("expired")
        return copy.deepcopy(self.devices_list)

    async def scene_library(self, sku: str) -> list[dict[str, Any]]:
        self.library_calls.append(sku)
        if self.library_fails:
            raise GoveeApiError("no library", 500)
        return LIBRARY_H6072


class FakePlatform:
    instances: list[FakePlatform] = []

    def __init__(self, session: Any = None, api_key: str = "") -> None:
        self.api_key = api_key
        lyra = {**copy.deepcopy(API_DEVICES[1]), "sku": "H6072", "device": LAN_LIGHT}
        self.api = copy.deepcopy(API_DEVICES) + [lyra]
        self.states: dict[str, list[dict[str, Any]]] = {}
        self.controls: list[tuple[str, dict[str, Any]]] = []
        self.reads: list[str] = []
        self.scene_reads: list[str] = []
        self.fail: dict[str, BaseException] = {}
        self.key_rejected = False
        self.paused = False
        self.rate: dict[str, Any] = {"day": "9990", "minute": "9"}
        self.on_key_rejected: Callable[[], None] | None = None
        self.scene_lists = {
            "scene": {"capabilities": [{"type": "devices.capabilities.dynamic_scene", "parameters": {"options": [
                {"name": "Sunrise", "value": {"paramId": 1681, "id": 1606}},
                {"name": "Forest", "value": {"paramId": 999999, "id": 999999}},
                {"name": "Forest", "value": {"paramId": 5, "id": 5}},
            ]}}]},
            "diy": {"capabilities": [{"type": "devices.capabilities.dynamic_scene", "parameters": {"options": [{"name": "Mine", "value": 8455}]}}]},
        }
        FakePlatform.instances.append(self)

    def pause_left(self) -> float:
        return 0.0

    def _maybe(self, name: str) -> None:
        if name in self.fail:
            raise self.fail[name]

    async def devices(self) -> list[dict[str, Any]]:
        self._maybe("devices")
        if self.api_key == "bad":
            raise GoveeKeyRejected("no", 401)
        return copy.deepcopy(self.api)

    async def state(self, sku: str, device: str) -> list[dict[str, Any]]:
        self.reads.append(device)
        self._maybe("state")
        return copy.deepcopy(self.states.get(device, []))

    async def control(self, sku: str, device: str, capability: dict[str, Any]) -> None:
        self._maybe("control")
        self.controls.append((device, capability))

    async def scenes(self, sku: str, device: str, kind: str) -> dict[str, Any]:
        self.scene_reads.append(device)
        return copy.deepcopy(self.scene_lists[kind])


class FakeIot:
    instances: list[FakeIot] = []

    def __init__(self, endpoint: str, client_id: str, topic: str, ctx: Any, on_message: Any, on_connection: Any) -> None:
        self.endpoint, self.client_id, self.account_topic = endpoint, client_id, topic
        self.on_message = on_message
        self.on_connection = on_connection
        self.connected = True
        self.failures = 0
        self.last_error = None
        self.commands: list[tuple[str, str, dict[str, Any]]] = []
        self.queries: list[str] = []
        self.publish_fails = False
        self.on_query: Callable[[], None] | None = None
        FakeIot.instances.append(self)

    def start(self) -> None:
        self.on_connection(True)

    async def stop(self) -> None:
        self.connected = False

    async def command(self, topic: str, cmd: str, data: dict[str, Any]) -> bool:
        if not self.connected or self.publish_fails:
            return False
        self.commands.append((topic, cmd, copy.deepcopy(data)))
        return True

    async def query_status(self, topic: str) -> bool:
        self.queries.append(topic)
        if self.on_query:
            self.on_query()
        await asyncio.sleep(0)
        return self.connected

    def report(self, device: str, state: dict[str, Any]) -> None:
        self.on_message({"device": device, "sku": "HX", "cmd": "status", "state": state})


class FakeLan:
    instances: list[FakeLan] = []

    def __init__(self, on_found: Any, on_status: Any) -> None:
        self.on_found = on_found
        self.on_status = on_status
        self.commands: list[tuple[str, str, dict[str, Any]]] = []
        self.queries: list[str] = []
        self.scans = 0
        self.running = True
        FakeLan.instances.append(self)

    async def start(self) -> None:
        pass

    def stop(self) -> None:
        self.running = False

    def scan(self) -> bool:
        self.scans += 1
        return True

    def command(self, ip: str, cmd: str, data: dict[str, Any]) -> bool:
        self.commands.append((ip, cmd, copy.deepcopy(data)))
        return True

    def query(self, ip: str) -> bool:
        self.queries.append(ip)
        return True


class FakeBle:
    instances: list[FakeBle] = []

    def __init__(self, hass: Any, on_status: Any, on_found: Any) -> None:
        self.hass = hass
        self.on_status = on_status
        self.on_found = on_found
        self.running = True
        self.in_range: set[str] = set()  # MACs treated as reachable (test sets these)
        self.commands: list[tuple[str, list[bytes]]] = []
        self.encrypted_hints: list[bool] = []  # the encrypted_hint passed with each command
        self.ok = True  # whether command() succeeds
        self.readback: dict[str, Any] = {}  # state the device "notifies" back during a command (read-back)
        FakeBle.instances.append(self)

    async def start(self) -> bool:
        return True

    def stop(self) -> None:
        self.running = False

    def watch(self, macs: Any, fan_macs: Any = ()) -> None:
        self.watched = {m.upper() for m in macs}
        self.fan_watched = {m.upper() for m in fan_macs}

    def known(self, mac: str) -> bool:
        return mac.upper() in self.in_range

    async def command(self, mac: str, frames: list[bytes], *, read_back: bool = True, encrypted_hint: bool = False) -> bool:
        self.commands.append((mac.upper(), list(frames)))
        self.encrypted_hints.append(encrypted_hint)
        if read_back and self.readback:  # simulate the device notifying its state back mid-command
            self.on_status(mac.upper(), dict(self.readback))
        return self.ok

    async def query(self, mac: str) -> bool:
        return await self.command(mac, [], read_back=True)

    def report(self, mac: str, state: dict[str, Any]) -> None:
        self.on_status(mac.upper(), state)


@pytest.fixture
def fakes() -> Generator[dict[str, Any]]:
    for cls in (FakeAccount, FakePlatform, FakeIot, FakeLan, FakeBle):
        cls.instances.clear()
    with (
        patch("custom_components.govee_connect.AccountClient", FakeAccount),
        patch("custom_components.govee_connect.PlatformClient", FakePlatform),
        patch("custom_components.govee_connect.config_flow.AccountClient", FakeAccount),
        patch("custom_components.govee_connect.config_flow.PlatformClient", FakePlatform),
        patch("custom_components.govee_connect.coordinator.IotClient", FakeIot),
        patch("custom_components.govee_connect.coordinator.LanClient", FakeLan),
        patch("custom_components.govee_connect.ble.BleClient", FakeBle),
        patch("custom_components.govee_connect.coordinator.tls_context", lambda iot: None),
    ):
        yield {}


def entry_for(api_key: str = "key", lan: bool = True, ble: bool = False) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        unique_id=EMAIL,
        title="Govee (3 devices)",
        data={
            "email": EMAIL,
            "client_id": mapping.client_id_for(EMAIL),
            "token": TOKEN,
            "account_id": "4242",
            "account_topic": "GA/account",
            "iot": {"endpoint": "x-ats.iot.us-east-1.amazonaws.com", "cert_pem": "C", "key_pem": "K"},
        },
        options={"api_key": api_key, "lan": lan, "ble": ble, "poll_minutes": 5},
    )


class Clock:
    def __init__(self, t: float = 1_800_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t

    def advance(self, s: float) -> None:
        self.t += s


async def setup(hass: HomeAssistant, api_key: str = "key", lan: bool = True, ble: bool = False) -> tuple[MockConfigEntry, GoveeCoordinator]:
    entry = entry_for(api_key, lan, ble)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry, entry.runtime_data


def fire(coordinator: GoveeCoordinator, name: str) -> bool:
    """Run a coordinator timer now (instead of waiting for it)."""
    handle = coordinator._timers.pop(name, None)
    if handle is None:
        return False
    callback, args = handle._callback, handle._args or ()  # type: ignore[attr-defined]
    handle.cancel()
    callback(*args)
    return True
