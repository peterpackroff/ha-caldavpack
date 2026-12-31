"""CalDavPack: your iCloud calendars as Home Assistant calendars, with full editing."""

from __future__ import annotations

import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.typing import ConfigType

from .client import ICloudClient
from .const import (
    CALDAV_URL,
    CONF_APP_PASSWORD,
    CONF_APPLE_ID,
    CONF_SERVER,
    DOMAIN,
    SERVICE_REFRESH,
)
from .coordinator import ICloudCoordinator

_LOGGER = logging.getLogger(__name__)

PLATFORMS = [Platform.CALENDAR]

type ICloudConfigEntry = ConfigEntry[ICloudCoordinator]


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the refresh service once for the whole integration."""

    async def _refresh(_call: ServiceCall) -> None:
        # A request, not a refresh: calls that come within a few seconds of each other are
        # collected into one check, so that the service cannot be used to hammer iCloud.
        for entry in hass.config_entries.async_loaded_entries(DOMAIN):
            await entry.runtime_data.async_request_refresh()

    hass.services.async_register(DOMAIN, SERVICE_REFRESH, _refresh)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ICloudConfigEntry) -> bool:
    client = ICloudClient(
        async_get_clientsession(hass),
        entry.data[CONF_APPLE_ID],
        entry.data[CONF_APP_PASSWORD],
        entry.data.get(CONF_SERVER, CALDAV_URL),
    )
    coordinator = ICloudCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    # No update listener: the options flow and the new-password flow reload the entry
    # themselves, and a listener on top of that would reload it a second time.
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ICloudConfigEntry) -> bool:
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
