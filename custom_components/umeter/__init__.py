"""The umeter.nl integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .client import UmeterClient
from .const import REQUEST_TIMEOUT
from .coordinator import UmeterCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]

type UmeterConfigEntry = ConfigEntry[UmeterCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: UmeterConfigEntry) -> bool:
    """Set up umeter.nl from a config entry."""
    client = UmeterClient(
        async_get_clientsession(hass),
        username=entry.data[CONF_USERNAME],
        password=entry.data[CONF_PASSWORD],
        timeout=REQUEST_TIMEOUT,
    )
    coordinator = UmeterCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()

    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: UmeterConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(
    hass: HomeAssistant, entry: UmeterConfigEntry
) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)
