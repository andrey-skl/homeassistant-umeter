"""Config, reauth and options flow tests (all HTTP is mocked)."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.umeter.client import (
    UmeterAddress,
    UmeterAuthError,
    UmeterConnectionError,
    UmeterResponseError,
)
from custom_components.umeter.const import (
    CONF_ACCOUNT_ID,
    CONF_EAN,
    CONF_SCAN_INTERVAL,
    DOMAIN,
)

from .helpers import entry_data, make_snapshot

VALIDATE = "custom_components.umeter.config_flow._async_validate"
FETCH = "custom_components.umeter.UmeterClient.async_fetch_snapshot"

ADDRESS = UmeterAddress(
    account_id="0a1b2c3d-1111-2222-3333-444455556666",
    ean="871687120000000001",
    city="Gouda",
    price_peak=0.26119,
    price_off_peak=0.20976,
)


async def _start_user_flow(hass):
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )


async def test_user_flow_creates_entry(hass, enable_custom_integrations):
    result = await _start_user_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] in ({}, None)

    with patch(VALIDATE, AsyncMock(return_value=(ADDRESS.account_id, [ADDRESS]))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "umeter.nl Gouda"
    assert result["data"] == entry_data()
    assert result["result"].unique_id == ADDRESS.account_id


async def test_user_flow_invalid_auth(hass, enable_custom_integrations):
    result = await _start_user_flow(hass)

    with patch(VALIDATE, AsyncMock(side_effect=UmeterAuthError("401"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "wrong"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_cannot_connect(hass, enable_custom_integrations):
    result = await _start_user_flow(hass)

    with patch(VALIDATE, AsyncMock(side_effect=UmeterConnectionError("offline"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_unknown_error(hass, enable_custom_integrations):
    result = await _start_user_flow(hass)

    with patch(VALIDATE, AsyncMock(side_effect=UmeterResponseError("weird"))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
        )

    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "unknown"}


async def test_duplicate_account_is_rejected(hass, enable_custom_integrations):
    existing = MockConfigEntry(
        domain=DOMAIN,
        title="umeter.nl Gouda",
        unique_id=ADDRESS.account_id,
        data=entry_data(),
    )
    existing.add_to_hass(hass)

    result = await _start_user_flow(hass)
    with patch(VALIDATE, AsyncMock(return_value=(ADDRESS.account_id, [ADDRESS]))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_USERNAME: "user@example.com", CONF_PASSWORD: "secret"},
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_reauth_updates_the_password(hass, enable_custom_integrations):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="umeter.nl Gouda",
        unique_id=ADDRESS.account_id,
        data=entry_data(),
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    with (
        patch(VALIDATE, AsyncMock(return_value=(ADDRESS.account_id, [ADDRESS]))),
        patch(FETCH, AsyncMock(return_value=make_snapshot())),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "new-secret"}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_PASSWORD] == "new-secret"
    assert entry.data[CONF_USERNAME] == "user@example.com"


async def test_reauth_rejects_a_different_account(hass, enable_custom_integrations):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="umeter.nl Gouda",
        unique_id=ADDRESS.account_id,
        data=entry_data(),
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    other = UmeterAddress(account_id="someone-else", ean="871687120000000002")

    with patch(VALIDATE, AsyncMock(return_value=("someone-else", [other]))):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_PASSWORD: "new-secret"}
        )

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data[CONF_PASSWORD] == "secret"


async def test_options_flow_changes_the_scan_interval(hass, enable_custom_integrations):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="umeter.nl Gouda",
        unique_id=ADDRESS.account_id,
        data=entry_data(),
    )
    entry.add_to_hass(hass)

    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "init"

    with patch(FETCH, AsyncMock(return_value=make_snapshot())):
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCAN_INTERVAL: 120}
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_SCAN_INTERVAL] == 120
