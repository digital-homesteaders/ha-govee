"""Diagnostics: connection, routes and every device's state, without the sign-in, certificate or key."""

from __future__ import annotations

from typing import Any

from homeassistant.components.diagnostics import async_redact_data
from homeassistant.const import CONF_EMAIL
from homeassistant.core import HomeAssistant

from .const import CONF_ACCOUNT_ID, CONF_ACCOUNT_TOPIC, CONF_API_KEY, CONF_CLIENT_ID, CONF_IOT, CONF_TOKEN
from .coordinator import GoveeConfigEntry

TO_REDACT = {CONF_EMAIL, CONF_TOKEN, CONF_CLIENT_ID, CONF_ACCOUNT_ID, CONF_ACCOUNT_TOPIC, CONF_IOT, CONF_API_KEY, "title", "unique_id"}


async def async_get_config_entry_diagnostics(hass: HomeAssistant, entry: GoveeConfigEntry) -> dict[str, Any]:
    return async_redact_data(
        {"entry": {"data": dict(entry.data), "options": dict(entry.options)}, "account": entry.runtime_data.diagnostics()},
        TO_REDACT,
    )
