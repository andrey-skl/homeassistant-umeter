"""Diagnostics for the umeter.nl integration."""

from __future__ import annotations

from dataclasses import asdict
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant


def _mask(value: str) -> str:
    """Mask a username/EAN, keeping only a short, non-identifying hint."""
    if not value:
        return ""
    if len(value) <= 4:
        return "*" * len(value)
    return f"{value[:2]}{'*' * (len(value) - 4)}{value[-2:]}"


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ConfigEntry
) -> dict[str, Any]:
    """Return diagnostics for a config entry, without secrets or personal data."""
    coordinator = getattr(entry, "runtime_data", None)
    snapshot = coordinator.data if coordinator is not None else None

    data = dict(entry.data)
    data[CONF_PASSWORD] = "**REDACTED**"
    if CONF_USERNAME in data:
        data[CONF_USERNAME] = _mask(str(data[CONF_USERNAME]))
    # The electricity EAN is persisted in the entry and was published in the clear
    # here while only the snapshot's copy was masked.
    for key, value in data.items():
        if isinstance(value, str) and "ean" in key.lower():
            data[key] = _mask(value)

    diagnostics: dict[str, Any] = {
        "entry": {
            "unique_id": entry.unique_id,
            "title": entry.title,
            "version": entry.version,
            "data": data,
            "options": dict(entry.options),
        },
        "coordinator": {
            "last_update_success": getattr(coordinator, "last_update_success", None),
            "update_interval_seconds": (
                coordinator.update_interval.total_seconds()
                if coordinator is not None and coordinator.update_interval
                else None
            ),
        },
    }

    if snapshot is None:
        diagnostics["snapshot"] = None
        return diagnostics

    address = asdict(snapshot.address)
    # Mask every meter identifier, not just the electricity one. gas_ean joined the
    # address in 0.2.0, and asdict() would otherwise publish the full gas EAN in
    # diagnostics despite the promise above; masking by key shape keeps the next
    # identifier added here from leaking the same way.
    for key, value in address.items():
        if isinstance(value, str) and "ean" in key.lower():
            address[key] = _mask(value)
    address.pop("street", None)

    diagnostics["snapshot"] = {
        "address": address,
        "fetched_at": snapshot.fetched_at.isoformat(),
        "begin_date": snapshot.begin_date,
        "period_start": snapshot.period_start.isoformat()
        if snapshot.period_start
        else None,
        "period_end": snapshot.period_end.isoformat() if snapshot.period_end else None,
        "interval_count": snapshot.interval_count,
        "values": {
            "electricity_consumption_total": snapshot.electricity_consumption_total,
            "electricity_consumption_peak": snapshot.electricity_consumption_peak,
            "electricity_consumption_off_peak": snapshot.electricity_consumption_off_peak,
            "electricity_return_total": snapshot.electricity_return_total,
            "electricity_return_peak": snapshot.electricity_return_peak,
            "electricity_return_off_peak": snapshot.electricity_return_off_peak,
            "gas_total": snapshot.gas_total,
            "gas_source": snapshot.gas_source,
        },
    }
    return diagnostics
