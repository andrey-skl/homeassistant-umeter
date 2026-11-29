"""Sensor tests: real entity setup in a Home Assistant test instance."""

from __future__ import annotations

from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.umeter.const import DOMAIN

from .helpers import entry_data, make_snapshot

FETCH = "custom_components.umeter.UmeterClient.async_fetch_snapshot"


def _entry() -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        title="umeter.nl Gouda",
        unique_id="0a1b2c3d-1111-2222-3333-444455556666",
        data=entry_data(),
        options={},
    )


def _entity_id(hass, suffix: str) -> str | None:
    registry = er.async_get(hass)
    for entry in er.async_entries_for_config_entry(registry, _CURRENT_ENTRY_ID[0]):
        if entry.unique_id.endswith(f"_{suffix}"):
            return entry.entity_id
    return None


_CURRENT_ENTRY_ID = [""]


async def _setup(hass, snapshot) -> MockConfigEntry:
    entry = _entry()
    entry.add_to_hass(hass)
    _CURRENT_ENTRY_ID[0] = entry.entry_id
    with patch(FETCH, AsyncMock(return_value=snapshot)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    return entry


async def test_electricity_energy_sensors(hass, enable_custom_integrations):
    await _setup(hass, make_snapshot())

    consumption_id = _entity_id(hass, "electricity_consumption")
    assert consumption_id is not None
    state = hass.states.get(consumption_id)

    # beginReadings (4707 + 6190) + deltas (1.5 + 0.05)
    assert float(state.state) == pytest.approx(10898.55)
    assert state.attributes["device_class"] == "energy"
    assert state.attributes["state_class"] == "total_increasing"
    assert state.attributes["unit_of_measurement"] == "kWh"
    assert state.attributes["meter_reading_date"] == "20260901"
    assert state.attributes["friendly_name"] == "umeter.nl Gouda Electricity consumption"

    peak = hass.states.get(_entity_id(hass, "electricity_consumption_peak"))
    off_peak = hass.states.get(_entity_id(hass, "electricity_consumption_off_peak"))
    assert float(peak.state) == pytest.approx(4708.5)
    assert float(off_peak.state) == pytest.approx(6190.05)
    assert peak.attributes["state_class"] == "total_increasing"
    assert off_peak.attributes["state_class"] == "total_increasing"

    # Return/production series (r281/r282) are published as well.
    returned = hass.states.get(_entity_id(hass, "electricity_return"))
    assert float(returned.state) == pytest.approx(150.3)
    assert returned.attributes["device_class"] == "energy"
    assert returned.attributes["state_class"] == "total_increasing"


async def test_tariff_sensors_are_not_totals(hass, enable_custom_integrations):
    await _setup(hass, make_snapshot())

    tariff_id = _entity_id(hass, "tariff_peak")
    state = hass.states.get(tariff_id)
    assert float(state.state) == pytest.approx(0.26119)
    assert state.attributes["unit_of_measurement"] == "EUR/kWh"
    assert state.attributes.get("state_class") is None


async def test_no_gas_entity_without_gas_data(hass, enable_custom_integrations):
    await _setup(hass, make_snapshot(with_gas=False))
    assert _entity_id(hass, "gas_consumption") is None


async def test_gas_sensor_uses_m3_and_total_increasing(hass, enable_custom_integrations):
    await _setup(hass, make_snapshot(with_gas=True))

    gas_id = _entity_id(hass, "gas_consumption")
    assert gas_id is not None
    state = hass.states.get(gas_id)
    assert float(state.state) == pytest.approx(3122.65)
    assert state.attributes["device_class"] == "gas"
    assert state.attributes["state_class"] == "total_increasing"
    assert state.attributes["unit_of_measurement"] == "m³"


async def test_gas_sensor_is_registered_when_the_first_gas_fetch_fails(
    hass, enable_custom_integrations
):
    """A transient gas failure must not hide the entity until a reload.

    Entities are only created during setup, so gating registration on gas_total
    meant one failed gas request at first refresh lost the entity for good. The gas
    meter is still there, so the entity exists and reports unavailable.
    """
    failed = make_snapshot(with_gas=True)
    assert failed.address.has_gas is True
    failed = replace(failed, gas_total=None, gas_source=None)

    await _setup(hass, failed)

    gas_id = _entity_id(hass, "gas_consumption")
    assert gas_id is not None
    assert hass.states.get(gas_id).state == "unknown"


async def test_no_gas_sensor_without_a_gas_meter(hass, enable_custom_integrations):
    await _setup(hass, make_snapshot())

    assert _entity_id(hass, "gas_consumption") is None


async def test_return_sensors_exist_when_the_meter_reports_zero(hass, enable_custom_integrations):
    """0.0 kWh returned is a real reading, not an absence of one."""
    snapshot = replace(
        make_snapshot(),
        electricity_return_total=0.0,
        electricity_return_peak=0.0,
        electricity_return_off_peak=0.0,
    )

    await _setup(hass, snapshot)

    return_id = _entity_id(hass, "electricity_return")
    assert return_id is not None
    assert float(hass.states.get(return_id).state) == pytest.approx(0.0)
    assert _entity_id(hass, "electricity_return_peak") is not None


async def test_stored_totals_survive_a_restart(hass, enable_custom_integrations):
    entry = await _setup(hass, make_snapshot())
    first = hass.states.get(_entity_id(hass, "electricity_consumption"))
    assert float(first.state) == pytest.approx(10898.55)

    # Unload, then let the API report a lower (corrected) reading.
    assert await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()

    lower = replace(
        make_snapshot(),
        electricity_consumption_total=10800.0,
        electricity_consumption_peak=4700.0,
    )
    with patch(FETCH, AsyncMock(return_value=lower)):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    state = hass.states.get(_entity_id(hass, "electricity_consumption"))
    assert float(state.state) == pytest.approx(10898.55)
    peak = hass.states.get(_entity_id(hass, "electricity_consumption_peak"))
    assert float(peak.state) == pytest.approx(4708.5)
