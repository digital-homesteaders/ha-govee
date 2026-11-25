"""Govee Connect: Govee lights and fans with live updates, LAN control and local scenes.

Port of hubitat-govee (github.com/digital-homesteaders/hubitat-govee). Protocol details come
from lasswellt/govee-homeassistant and wez/govee2mqtt (MIT; see NOTICE).
"""

from __future__ import annotations

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import AccountClient, PlatformClient
from .const import CONF_API_KEY, CONF_CLIENT_ID, DOMAIN
from .coordinator import GoveeConfigEntry, GoveeCoordinator

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.FAN, Platform.LIGHT, Platform.SENSOR, Platform.SWITCH]
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup_entry(hass: HomeAssistant, entry: GoveeConfigEntry) -> bool:
    session = async_get_clientsession(hass)
    key = (entry.options.get(CONF_API_KEY) or "").strip()
    coordinator = GoveeCoordinator(
        hass, entry, AccountClient(session, entry.data[CONF_CLIENT_ID]), PlatformClient(session, key) if key else None
    )
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    # The account's own device, holding the live connection and API sensors.
    dr.async_get(hass).async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, entry.entry_id)},
        name="Govee account",
        manufacturer="Govee",
        model="Cloud account",
        entry_type=dr.DeviceEntryType.SERVICE,
    )
    entry.async_on_unload(entry.add_update_listener(_options_changed))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _options_changed(hass: HomeAssistant, entry: GoveeConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: GoveeConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_config_entry_device(hass: HomeAssistant, entry: GoveeConfigEntry, device: dr.DeviceEntry) -> bool:
    """A device can be removed once it's no longer on the Govee account."""
    devices = entry.runtime_data.devices
    return not any(domain == DOMAIN and (ident in devices or ident == entry.entry_id) for domain, ident in device.identifiers)
