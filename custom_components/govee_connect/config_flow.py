"""Config, reauth and options flows.

Sign-in is the Govee Home app's own: email and password, then the code Govee emails when it
sees a new "phone". The password lives only in this flow while the code is awaited; Home
Assistant keeps the sign-in token and the account's device certificate, never the password.
The Platform API key is optional (fan speed, mode and oscillation, scenes, devices that don't
report live, and a fall-back).
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry, ConfigFlow, ConfigFlowResult, OptionsFlow
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers import selector
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from . import mapping
from .api import (
    AccountClient,
    GoveeAuthError,
    GoveeBadCode,
    GoveeError,
    GoveeKeyRejected,
    GoveeNeedsCode,
    PlatformClient,
)
from .const import (
    CONF_ACCOUNT_ID,
    CONF_ACCOUNT_TOPIC,
    CONF_API_KEY,
    CONF_BLE,
    CONF_CLIENT_ID,
    CONF_IOT,
    CONF_LAN,
    CONF_POLL_MINUTES,
    CONF_TOKEN,
    DEFAULT_POLL_MINUTES,
    DOMAIN,
    POLL_CHOICES,
)

_LOGGER = logging.getLogger(__name__)
CONF_CODE = "code"

PASSWORD_SELECTOR = selector.TextSelector(
    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD, autocomplete="current-password")
)
USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.EMAIL, autocomplete="username")
        ),
        vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR,
    }
)
CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): str})
API_KEY_SCHEMA = vol.Schema(
    {vol.Optional(CONF_API_KEY): selector.TextSelector(selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD))}
)


def _options_schema(options: Mapping[str, Any]) -> vol.Schema:
    return vol.Schema(
        {
            vol.Optional(CONF_API_KEY, description={"suggested_value": options.get(CONF_API_KEY, "")}): selector.TextSelector(
                selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
            ),
            vol.Required(CONF_LAN, default=options.get(CONF_LAN, True)): bool,
            vol.Required(CONF_BLE, default=options.get(CONF_BLE, False)): bool,
            vol.Required(CONF_POLL_MINUTES, default=str(options.get(CONF_POLL_MINUTES, DEFAULT_POLL_MINUTES))): selector.SelectSelector(
                selector.SelectSelectorConfig(options=[str(m) for m in POLL_CHOICES], translation_key=CONF_POLL_MINUTES)
            ),
        }
    )


def _bluetooth_available(hass: Any) -> bool:
    """True if Home Assistant has a connectable Bluetooth adapter or proxy, so enabling the BLE
    transport can actually do something."""
    try:
        from homeassistant.components import bluetooth
    except ImportError:
        return False
    try:
        return bool(bluetooth.async_scanner_count(hass, connectable=True))
    except (RuntimeError, KeyError):  # the Bluetooth integration isn't set up
        return False


async def _check_api_key(flow: ConfigFlow | OptionsFlow, key: str) -> str | None:
    """An error key, or None when the key works (or is empty)."""
    if not key.strip():
        return None
    try:
        await PlatformClient(async_get_clientsession(flow.hass), key).devices()
    except GoveeKeyRejected:
        return "invalid_api_key"
    except GoveeError as err:
        _LOGGER.debug("Govee API key check failed: %s", err)
        return "cannot_connect"
    return None


class GoveeConnectConfigFlow(ConfigFlow, domain=DOMAIN):
    """Add a Govee account."""

    VERSION = 1

    def __init__(self) -> None:
        self._email = ""
        self._password = ""
        self._login: dict[str, Any] = {}
        self._iot: dict[str, Any] = {}
        self._count = 0

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> GoveeOptionsFlow:
        return GoveeOptionsFlow()

    def _account(self) -> AccountClient:
        return AccountClient(async_get_clientsession(self.hass), mapping.client_id_for(self._email))

    async def _sign_in(self, code: str | None) -> str | None:
        """Sign in (with the emailed code, the second time); an error key, "code" when Govee emailed one, or None."""
        account = self._account()
        try:
            self._login = await account.login(self._email, self._password, code)
            self._iot = await account.iot_key(self._login["token"])
            try:
                self._count = len(await account.devices(self._login["token"]))
            except GoveeError:
                self._count = 0
        except GoveeNeedsCode:
            try:
                await account.request_code(self._email)
            except GoveeError as err:
                _LOGGER.debug("Govee verification code request failed: %s", err)
                return "code_not_sent"
            return "code"
        except GoveeBadCode:
            return "invalid_code"
        except GoveeAuthError:
            self._password = ""
            return "invalid_auth"
        except GoveeError as err:
            _LOGGER.debug("Govee sign-in failed: %s", err)
            return "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected error signing in to Govee")
            return "unknown"
        # Signed in: the password is no longer needed.
        self._password = ""
        return None

    def _entry_data(self) -> dict[str, Any]:
        return {
            CONF_EMAIL: self._email,
            CONF_CLIENT_ID: mapping.client_id_for(self._email),
            CONF_TOKEN: self._login["token"],
            CONF_ACCOUNT_ID: self._login.get("accountId"),
            CONF_ACCOUNT_TOPIC: self._login.get("topic"),
            CONF_IOT: self._iot,
        }

    async def _after_sign_in(self, error: str | None) -> ConfigFlowResult | str | None:
        """Where a sign-in attempt leads: the code step, the next step, or an error key for the form."""
        if error == "code":
            return self.async_show_form(
                step_id="code",
                data_schema=CODE_SCHEMA,  # type: ignore[arg-type]
                description_placeholders={"email": self._email},
            )
        if error:
            return error
        if self.source == "reauth":
            # The entry's update listener reloads it (async_update_reload_and_abort would reload it twice,
            # and HA 2026.12 refuses it for an entry with an update listener).
            entry = self._get_reauth_entry()
            self.hass.config_entries.async_update_entry(entry, data={**entry.data, **self._entry_data()})
            return self.async_abort(reason="reauth_successful")
        return await self.async_step_api_key()

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip()
            self._password = user_input[CONF_PASSWORD]
            await self.async_set_unique_id(self._email.lower())
            self._abort_if_unique_id_configured()
            result = await self._after_sign_in(await self._sign_in(None))
            if not isinstance(result, str):
                return result  # type: ignore[return-value]
            errors["base"] = result
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(USER_SCHEMA, {CONF_EMAIL: self._email or None}),  # type: ignore[arg-type]
            errors=errors,
        )

    async def async_step_code(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            code = str(user_input[CONF_CODE]).strip()
            if not self._password:
                return self.async_abort(reason="password_expired")
            if not code.isdigit() or not 4 <= len(code) <= 8:
                errors["base"] = "invalid_code"
            else:
                error = await self._sign_in(code)
                result = await self._after_sign_in(error)
                if not isinstance(result, str):
                    return result  # type: ignore[return-value]
                errors["base"] = result
        return self.async_show_form(
            step_id="code",
            data_schema=CODE_SCHEMA,  # type: ignore[arg-type]
            errors=errors,
            description_placeholders={"email": self._email},
        )

    async def async_step_api_key(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            key = (user_input.get(CONF_API_KEY) or "").strip()
            error = await _check_api_key(self, key)
            if error:
                errors["base"] = error
            else:
                return self.async_create_entry(
                    title=f"Govee ({self._count} device{'' if self._count == 1 else 's'})",
                    data=self._entry_data(),
                    options={CONF_API_KEY: key, CONF_LAN: True, CONF_POLL_MINUTES: DEFAULT_POLL_MINUTES},
                )
        return self.async_show_form(
            step_id="api_key",
            data_schema=API_KEY_SCHEMA,  # type: ignore[arg-type]
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        self._email = entry_data[CONF_EMAIL]
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            self._password = user_input[CONF_PASSWORD]
            result = await self._after_sign_in(await self._sign_in(None))
            if not isinstance(result, str):
                return result  # type: ignore[return-value]
            errors["base"] = result
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema({vol.Required(CONF_PASSWORD): PASSWORD_SELECTOR}),  # type: ignore[arg-type]
            errors=errors,
            description_placeholders={"email": self._email},
        )


class GoveeOptionsFlow(OptionsFlow):
    """The API key, LAN control and the poll interval."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            key = (user_input.get(CONF_API_KEY) or "").strip()
            turning_on_ble = user_input.get(CONF_BLE) and not self.config_entry.options.get(CONF_BLE)
            if turning_on_ble and not _bluetooth_available(self.hass):
                # Can't turn Bluetooth on without a connectable adapter/proxy: it would do nothing. Only
                # gate the enable transition, so saving other options later never blocks when BLE is on
                # and a proxy happens to be offline at that moment.
                errors["base"] = "no_bluetooth"
            else:
                error = await _check_api_key(self, key) if key != self.config_entry.options.get(CONF_API_KEY) else None
                if error:
                    errors["base"] = error
                else:
                    return self.async_create_entry(
                        data={
                            CONF_API_KEY: key,
                            CONF_LAN: user_input[CONF_LAN],
                            CONF_BLE: user_input[CONF_BLE],
                            CONF_POLL_MINUTES: int(user_input[CONF_POLL_MINUTES]),
                        }
                    )
        return self.async_show_form(
            step_id="init",
            data_schema=_options_schema(user_input or self.config_entry.options),  # type: ignore[arg-type]
            errors=errors,
        )
