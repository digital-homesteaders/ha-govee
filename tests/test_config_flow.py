"""Sign-in with the emailed code, the optional API key, errors, reauth and options."""

from __future__ import annotations

from typing import Any
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.govee_connect import mapping
from custom_components.govee_connect.api import GoveeAuthError, GoveeConnectionError
from custom_components.govee_connect.const import DOMAIN

from .conftest import EMAIL, TOKEN, FakeAccount, setup

USER = {"email": f" {EMAIL} ", "password": "pw-secret"}


async def _start(hass: HomeAssistant) -> dict[str, Any]:
    return await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})  # type: ignore[return-value]


def _needs_code(monkey: bool = True) -> None:
    original = FakeAccount.__init__

    def init(self: FakeAccount, *a: Any) -> None:
        original(self, *a)
        self.needs_code = monkey

    FakeAccount.__init__ = init  # type: ignore[method-assign]
    FakeAccount._original_init = original  # type: ignore[attr-defined]


def _restore() -> None:
    if hasattr(FakeAccount, "_original_init"):
        FakeAccount.__init__ = FakeAccount._original_init  # type: ignore[method-assign]
        del FakeAccount._original_init


async def test_sign_in_with_code_and_api_key(hass: HomeAssistant, fakes: None) -> None:
    _needs_code()
    try:
        result = await _start(hass)
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
        assert result["type"] is FlowResultType.FORM and result["step_id"] == "code"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "12ab"})
        assert result["errors"] == {"base": "invalid_code"}
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": " 123456 "})
    finally:
        _restore()
    assert result["step_id"] == "api_key"
    assert FakeAccount.instances[-1].codes[-1] == "123456"
    assert FakeAccount.instances[-1].client_id == mapping.client_id_for(EMAIL)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": "bad"})
    assert result["errors"] == {"base": "invalid_api_key"}
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"api_key": " key "})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Govee (4 devices)"
    data = result["data"]
    assert data["email"] == EMAIL and data["token"] == TOKEN and data["account_topic"] == "GA/account" and data["account_id"] == "4242"
    assert data["iot"]["cert_pem"] == "C"
    assert result["options"] == {"api_key": "key", "lan": True, "poll_minutes": 5}
    # The password is nowhere in the entry.
    assert "pw-secret" not in str(result["data"]) + str(result["options"])
    await hass.async_block_till_done()


async def test_no_api_key_and_duplicates(hass: HomeAssistant, fakes: None) -> None:
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
    assert result["type"] is FlowResultType.CREATE_ENTRY and result["options"]["api_key"] == ""
    await hass.async_block_till_done()
    result = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"email": EMAIL.upper(), "password": "x"})
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "already_configured"


async def test_errors(hass: HomeAssistant, fakes: None) -> None:
    result = await _start(hass)
    for exc, key in ((GoveeAuthError("no"), "invalid_auth"), (GoveeConnectionError("down"), "cannot_connect"), (RuntimeError("odd"), "unknown")):
        original = FakeAccount.login

        async def failing(self: FakeAccount, *a: Any, exc: BaseException = exc) -> Any:
            raise exc

        FakeAccount.login = failing  # type: ignore[method-assign]
        try:
            result = await hass.config_entries.flow.async_configure(result["flow_id"], USER)
        finally:
            FakeAccount.login = original  # type: ignore[method-assign]
        assert result["type"] is FlowResultType.FORM and result["errors"] == {"base": key}, (key, result.get("reason"))


async def test_reauth_with_code(hass: HomeAssistant, fakes: None) -> None:
    entry, _ = await setup(hass)
    _needs_code()
    try:
        result = await entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"password": "new"})
        assert result["step_id"] == "code"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": "654321"})
    finally:
        _restore()
    assert result["type"] is FlowResultType.ABORT and result["reason"] == "reauth_successful"
    assert entry.data["token"] == TOKEN
    await hass.async_block_till_done()


async def test_options(hass: HomeAssistant, fakes: None) -> None:
    entry, _ = await setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "init"
    result = await hass.config_entries.options.async_configure(result["flow_id"], {"api_key": "bad", "lan": False, "ble": False, "poll_minutes": "10"})
    assert result["errors"] == {"base": "invalid_api_key"}
    with patch("custom_components.govee_connect.config_flow._bluetooth_available", return_value=True):
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"api_key": "other", "lan": False, "ble": True, "poll_minutes": "10"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options == {"api_key": "other", "lan": False, "ble": True, "poll_minutes": 10}
    coordinator = entry.runtime_data
    assert coordinator.lan is None and coordinator.update_interval.total_seconds() == 600


async def test_options_ble_needs_a_bluetooth_adapter(hass: HomeAssistant, fakes: None) -> None:
    # Bluetooth can't be enabled when Home Assistant has no connectable adapter/proxy: it would do nothing.
    entry, _ = await setup(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    with patch("custom_components.govee_connect.config_flow._bluetooth_available", return_value=False):
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"lan": True, "ble": True, "poll_minutes": "10"})
    assert result["errors"] == {"base": "no_bluetooth"}
    # With Bluetooth available, the same input saves.
    with patch("custom_components.govee_connect.config_flow._bluetooth_available", return_value=True):
        result = await hass.config_entries.options.async_configure(result["flow_id"], {"lan": True, "ble": True, "poll_minutes": "10"})
    assert result["type"] is FlowResultType.CREATE_ENTRY and entry.options["ble"] is True
