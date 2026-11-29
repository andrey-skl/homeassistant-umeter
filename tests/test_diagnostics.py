"""Diagnostics tests: no meter identifier may leave the system in the clear."""

from __future__ import annotations

import json
from unittest.mock import AsyncMock, patch

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.umeter.const import DOMAIN
from custom_components.umeter.diagnostics import async_get_config_entry_diagnostics

from .helpers import entry_data, make_snapshot

FETCH = "custom_components.umeter.UmeterClient.async_fetch_snapshot"

ELECTRICITY_EAN = "871687120000000001"
GAS_EAN = "871687130000000009"


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="umeter.nl Gouda",
        unique_id="0a1b2c3d-1111-2222-3333-444455556666",
        data=entry_data(),
        options={},
    )


async def _setup(hass, snapshot) -> MockConfigEntry:
    entry = _entry()
    entry.add_to_hass(hass)
    with patch(FETCH, AsyncMock(return_value=snapshot)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_diagnostics_mask_both_meter_identifiers(hass, enable_custom_integrations):
    """The gas EAN is as identifying as the electricity one and must be masked too.

    asdict() over the address published gas_ean in full once 0.2.0 added it, while
    only address["ean"] was masked.
    """
    entry = await _setup(hass, make_snapshot(with_gas=True))
    assert entry.runtime_data.data.address.gas_ean == GAS_EAN

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    address = diagnostics["snapshot"]["address"]
    assert address["ean"] != ELECTRICITY_EAN
    assert address["gas_ean"] != GAS_EAN
    assert address["ean"].startswith("87") and address["ean"].endswith("01")
    assert address["gas_ean"].startswith("87") and address["gas_ean"].endswith("09")

    # Nothing anywhere in the blob may carry either identifier in the clear.
    blob = json.dumps(diagnostics, default=str)
    assert ELECTRICITY_EAN not in blob
    assert GAS_EAN not in blob
    # The street is personal data and stays out entirely.
    assert "street" not in address


async def test_diagnostics_stay_serialisable(hass, enable_custom_integrations):
    """Diagnostics get pasted into issues, so they must be plain JSON."""
    entry = await _setup(hass, make_snapshot())

    diagnostics = await async_get_config_entry_diagnostics(hass, entry)

    json.dumps(diagnostics, default=str)
    assert diagnostics["snapshot"]["values"]["electricity_consumption_total"] == 10898.55