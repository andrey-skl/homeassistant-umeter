"""Cumulative meter totals: monotonic merge, independent of Home Assistant."""

from __future__ import annotations

from dataclasses import replace

from .client import UmeterSnapshot

# Snapshot fields that must never move backwards.
MONOTONIC_FIELDS = (
    "electricity_consumption_total",
    "electricity_consumption_peak",
    "electricity_consumption_off_peak",
    "electricity_return_total",
    "electricity_return_peak",
    "electricity_return_off_peak",
    "gas_total",
)


def merge_monotonic(
    snapshot: UmeterSnapshot, stored: dict[str, float]
) -> tuple[UmeterSnapshot, dict[str, float], bool]:
    """Keep the highest value ever seen for every cumulative counter.

    Returns the (possibly adjusted) snapshot, the totals to persist and
    whether those totals changed.
    """
    updates: dict[str, float] = {}
    totals = dict(stored)
    changed = False

    for field in MONOTONIC_FIELDS:
        candidate = getattr(snapshot, field)
        if candidate is None:
            continue
        previous = totals.get(field)
        if previous is not None and candidate < previous:
            updates[field] = previous
            continue
        updates[field] = candidate
        if previous is None or candidate > previous:
            totals[field] = candidate
            changed = True

    if not updates:
        return snapshot, totals, changed
    return replace(snapshot, **updates), totals, changed
