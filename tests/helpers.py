"""Shared helpers for the Home Assistant facing tests."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from homeassistant.const import CONF_PASSWORD, CONF_USERNAME

from custom_components.umeter.client import (
    LOCAL_TZ,
    UmeterAddress,
    UmeterSnapshot,
    build_snapshot,
    parse_customer,
)
from custom_components.umeter.const import CONF_ACCOUNT_ID, CONF_EAN

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


def customer_payload(with_gas: bool = False) -> dict:
    """Account payload; the gas variant carries a gEan on the address."""
    return load_fixture("customer_gas.json" if with_gas else "customer.json")


def p4_payload() -> dict:
    return load_fixture("p4.json")


def gas_p4_payload() -> dict:
    """The gas metering point's own P4 payload, counter r180."""
    return load_fixture("p4_gas.json")


def make_snapshot(with_gas: bool = False) -> UmeterSnapshot:
    _, addresses = parse_customer(customer_payload(with_gas))
    return build_snapshot(
        addresses[0],
        customer_payload(with_gas),
        p4_payload(),
        gas_p4_payload=gas_p4_payload() if with_gas else None,
        now=datetime(2026, 9, 2, 10, 0, tzinfo=LOCAL_TZ),
    )


def make_address() -> UmeterAddress:
    _, addresses = parse_customer(customer_payload())
    return addresses[0]


def entry_data() -> dict:
    return {
        CONF_USERNAME: "user@example.com",
        CONF_PASSWORD: "secret",
        CONF_ACCOUNT_ID: "0a1b2c3d-1111-2222-3333-444455556666",
        CONF_EAN: "871687120000000001",
    }
