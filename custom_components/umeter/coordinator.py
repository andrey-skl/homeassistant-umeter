"""Data update coordinator for umeter.nl."""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_SCAN_INTERVAL
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .client import (
    UmeterAddress,
    UmeterAuthError,
    UmeterClient,
    UmeterConnectionError,
    UmeterError,
    UmeterSnapshot,
)
from .const import (
    CONF_ACCOUNT_ID,
    CONF_EAN,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    LOOKBACK_DAYS,
    STORAGE_KEY_PREFIX,
    STORAGE_VERSION,
)
from .totals import merge_monotonic

_LOGGER = logging.getLogger(__name__)


class UmeterCoordinator(DataUpdateCoordinator[UmeterSnapshot]):
    """Poll umeter.nl and hand a snapshot to the sensors."""

    config_entry: ConfigEntry

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: UmeterClient
    ) -> None:
        interval = entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(minutes=int(interval)),
        )
        self.config_entry = entry
        self.client = client
        self.address = UmeterAddress(
            account_id=entry.data.get(CONF_ACCOUNT_ID, ""),
            ean=entry.data[CONF_EAN],
        )
        self._store: Store[dict[str, Any]] = Store(
            hass,
            STORAGE_VERSION,
            f"{STORAGE_KEY_PREFIX}.{entry.entry_id}",
        )
        self._totals: dict[str, float] | None = None

    async def _async_update_data(self) -> UmeterSnapshot:
        try:
            snapshot = await self.client.async_fetch_snapshot(
                self.address, lookback_days=LOOKBACK_DAYS
            )
        except UmeterAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except (UmeterConnectionError, UmeterError) as err:
            raise UpdateFailed(str(err)) from err

        self.address = snapshot.address
        return await self._async_apply_monotonic_totals(snapshot)

    async def _async_load_totals(self) -> dict[str, float]:
        """Load the persisted meter totals once."""
        if self._totals is None:
            stored = await self._store.async_load() or {}
            self._totals = {
                key: float(value)
                for key, value in stored.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }
            _LOGGER.debug("restored meter totals: %s", self._totals)
        return self._totals

    async def _async_apply_monotonic_totals(
        self, snapshot: UmeterSnapshot
    ) -> UmeterSnapshot:
        """Never report a lower cumulative value than the one we already had.

        The API returns the absolute reading that belonged to the *start* of
        the requested window plus per-period deltas. When the window slides
        forward, or when the grid operator corrects history, the recomputed
        value can dip slightly. Persisting the maximum keeps the
        ``total_increasing`` long-term statistics of the Energy dashboard
        sane across restarts and corrections.
        """
        totals = await self._async_load_totals()
        merged, updated, changed = merge_monotonic(snapshot, totals)
        self._totals = updated
        if changed:
            await self._store.async_save(updated)
        return merged
