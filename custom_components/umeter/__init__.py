"""The umeter.nl integration."""

from __future__ import annotations

import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, Platform
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store

from .backfill import StatisticsUnavailable, async_backfill_statistics
from .client import UmeterClient
from .const import REQUEST_TIMEOUT, STORAGE_KEY_PREFIX, STORAGE_VERSION
from .coordinator import UmeterCoordinator

PLATFORMS: list[Platform] = [Platform.SENSOR]

BACKFILL_STORAGE_VERSION = 1

_LOGGER = logging.getLogger(__name__)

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

    # The entities exist once the platforms are forwarded, so the history the API
    # already returned can be imported against them. Backgrounded on purpose: a
    # slow or busy recorder must not delay or fail the setup of a working entry.
    entry.async_create_background_task(
        hass,
        _async_backfill_once(hass, entry, coordinator),
        "umeter statistics backfill",
    )
    return True


async def _async_backfill_once(
    hass: HomeAssistant, entry: UmeterConfigEntry, coordinator: UmeterCoordinator
) -> None:
    """Import the history the API returns, the first time this entry is set up."""
    store: Store[dict[str, Any]] = Store(
        hass,
        BACKFILL_STORAGE_VERSION,
        f"{STORAGE_KEY_PREFIX}.backfill.{entry.entry_id}",
    )
    try:
        stored = await store.async_load() or {}
        if stored.get("statistics_backfilled"):
            return

        snapshot = coordinator.data
        if snapshot is None:
            return

        result = await async_backfill_statistics(hass, entry, snapshot)
    except StatisticsUnavailable as err:
        # Leave the marker unset so a later start tries again.
        _LOGGER.debug("skipping statistics backfill for now: %s", err)
        return
    except Exception:  # noqa: BLE001 - a backfill must never break the entry
        _LOGGER.exception("unexpected error while backfilling statistics")
        return

    if not result.complete:
        # Something could not be resolved yet - typically a transient gas or history
        # fetch failure on the first poll. Leave the marker unset so the next start
        # imports it, instead of finishing the entry without that series.
        _LOGGER.debug("backfill unfinished, still pending: %s", ", ".join(result.pending))
        return

    await store.async_save(
        {"statistics_backfilled": True, "imported": result.imported}
    )


async def async_unload_entry(hass: HomeAssistant, entry: UmeterConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def _async_update_listener(
    hass: HomeAssistant, entry: UmeterConfigEntry
) -> None:
    """Reload the entry when its options change."""
    await hass.config_entries.async_reload(entry.entry_id)
