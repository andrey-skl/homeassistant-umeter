"""Backfill tests: the history the API returns becomes long-term statistics."""

from __future__ import annotations

import asyncio
import time
from dataclasses import replace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.recorder.statistics import get_last_statistics
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from custom_components.umeter.const import STORAGE_KEY_PREFIX

from custom_components.umeter import _async_backfill_once
from custom_components.umeter.backfill import (
    PUBLISHED_ATTR,
    SERIES,
    BackfillResult,
    published_total,
    StatisticsUnavailable,
    async_backfill_statistics,
    build_statistics_rows,
    find_entity_id,
)
from custom_components.umeter.client import parse_customer, reading_series
from custom_components.umeter.const import DOMAIN
from custom_components.umeter.sensor import SENSOR_DESCRIPTIONS
from pytest_homeassistant_custom_component.common import MockConfigEntry

from .helpers import entry_data, load_fixture, make_snapshot

FETCH = "custom_components.umeter.UmeterClient.async_fetch_snapshot"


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


async def _rows(hass, statistic_id: str) -> list[dict]:
    stats = await hass.async_add_executor_job(
        get_last_statistics, hass, 50, statistic_id, False, {"state", "sum"}
    )
    # The recorder hands these back newest-first; history reads oldest-first.
    return sorted(stats.get(statistic_id, []), key=lambda row: row["start"])


async def _wait_for_rows(
    hass, recorder, statistic_id: str, timeout: float = 5.0
) -> list[dict]:
    """Wait for the background backfill to land its rows.

    The backfill runs as a background task whose first step is a Store read, so
    block_till_done alone can return before the import has even been queued.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        rows = await _rows(hass, statistic_id)
        if rows:
            return rows
        await hass.async_block_till_done()
        await recorder.async_block_till_done()
        await asyncio.sleep(0.05)
    return await _rows(hass, statistic_id)


async def _stored_marker(hass, entry) -> dict:
    """Read back what the backfill recorded, if anything."""
    store = Store(hass, 1, f"{STORAGE_KEY_PREFIX}.backfill.{entry.entry_id}")
    return await store.async_load() or {}


async def _wait_for_marker(hass, recorder, entry, timeout: float = 10.0) -> dict:
    """Wait for the background backfill to record itself.

    Asserting the marker straight after setup races the background task: its first
    step is a Store read, so on a slow runner the marker is not written yet.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        mark = await _stored_marker(hass, entry)
        if mark.get("statistics_backfilled"):
            return mark
        await hass.async_block_till_done()
        await recorder.async_block_till_done()
        await asyncio.sleep(0.05)
    return await _stored_marker(hass, entry)


async def _settle(hass, recorder, rounds: int = 12) -> None:
    """Give a background attempt every chance to finish before asserting absence."""
    for _ in range(rounds):
        await hass.async_block_till_done()
        await recorder.async_block_till_done()
        await asyncio.sleep(0.02)


# --- the series itself -------------------------------------------------------


def test_series_last_point_matches_what_the_sensor_publishes() -> None:
    """The backfilled series must agree with the entity's own cumulative total.

    Two independent code paths: readings_from_p4 derives the published total, and
    reading_series rebuilds the per-period points. If they disagree the dashboard
    would show a jump at install.
    """
    snapshot = make_snapshot()
    points = reading_series(snapshot.electricity_payload, ("r181", "r182"))

    assert points, "fixture must contain periods"
    assert points[-1].state == pytest.approx(snapshot.electricity_consumption_total)
    # The window start reading is the published total minus every delta.
    assert points[0].state - points[0].consumed == pytest.approx(
        points[-1].state - points[-1].consumed
    )
    # Deltas accumulate monotonically.
    assert [p.consumed for p in points] == sorted(p.consumed for p in points)


def test_gas_series_matches_the_gas_total() -> None:
    snapshot = make_snapshot(with_gas=True)
    points = reading_series(snapshot.gas_payload, ("r180",))

    assert points
    assert points[-1].state == pytest.approx(snapshot.gas_total)


def test_rows_start_with_a_zero_baseline() -> None:
    """Without a baseline the first period has nothing to be measured against."""
    snapshot = make_snapshot()
    points = reading_series(snapshot.electricity_payload, ("r181", "r182"))
    rows = build_statistics_rows(points)

    assert rows[0]["sum"] == 0.0
    assert rows[0]["state"] == pytest.approx(points[0].state - points[0].consumed)
    # Every later row is cumulative and strictly after the baseline.
    starts = [row["start"] for row in rows]
    assert starts == sorted(starts)
    assert len(set(starts)) == len(starts), "one row per hour"
    for row in rows[1:]:
        assert row["start"] > rows[0]["start"]
        assert row["sum"] > rows[0]["sum"]
    assert rows[-1]["sum"] == pytest.approx(points[-1].consumed)
    assert rows[-1]["state"] == pytest.approx(points[-1].state)


def test_sub_hourly_periods_are_folded_into_their_hour() -> None:
    """The API returns 15-minute rows for short windows; statistics are hourly."""
    snapshot = make_snapshot()
    points = reading_series(snapshot.electricity_payload, ("r181", "r182"))
    assert any(point.end.minute for point in points), "fixture is sub-hourly"

    rows = build_statistics_rows(points)

    assert len(rows) < len(points) + 1, "periods must have been folded together"
    hourly = [dt_util.as_utc(row["start"]) for row in rows]
    assert len(set(hourly)) == len(hourly), "no two rows may share a UTC instant"
    # The last row carries the last period's cumulative values, whichever period
    # within that hour it was.
    assert rows[-1]["state"] == pytest.approx(points[-1].state)
    assert rows[-1]["sum"] == pytest.approx(points[-1].consumed)


def test_rows_are_top_of_the_hour() -> None:
    """The recorder rejects anything else, so this must hold for real payloads."""
    rows = build_statistics_rows(
        reading_series(make_snapshot().electricity_payload, ("r181", "r182"))
    )

    for row in rows:
        assert row["start"].minute == 0
        assert row["start"].second == 0
        assert row["start"].microsecond == 0
        assert row["start"].tzinfo is not None


def test_no_points_produces_no_rows() -> None:
    assert build_statistics_rows(()) == []


def test_daily_periods_are_stamped_on_their_own_day() -> None:
    """A statistics row belongs to the period it describes, not the one after it."""
    payload = {
        "beginReadings": {"r181": 100.0, "r182": 50.0},
        "aData": [
            {
                "dateFrom": "2026-09-01 00:00:00",
                "dateTo": "2026-09-02 00:00:00",
                "usage": {"r181": 1.0, "r182": 2.0},
            },
            {
                "dateFrom": "2026-09-02 00:00:00",
                "dateTo": "2026-09-03 00:00:00",
                "usage": {"r181": 3.0, "r182": 4.0},
            },
        ],
    }
    rows = build_statistics_rows(reading_series(payload, ("r181", "r182")))

    by_day = {row["start"].date().isoformat(): row["sum"] for row in rows[1:]}
    assert by_day == {"2026-09-01": 3.0, "2026-09-02": 10.0}
    assert rows[0]["start"] < rows[1]["start"], "the anchor sits before the first day"


def test_first_hour_usage_is_not_moved_to_a_later_hour() -> None:
    """The baseline hour must not swallow the first period's own consumption.

    With sub-hourly data the first period ends inside the baseline hour. Dropping it
    would attribute its kWh to whatever hour comes next.
    """
    points = reading_series(make_snapshot().electricity_payload, ("r181", "r182"))
    rows = build_statistics_rows(points)

    first_period_bucket = points[0].end.replace(minute=0, second=0, microsecond=0)
    assert rows[1]["start"] == first_period_bucket, "first period keeps its own hour"
    # That hour's row carries the cumulative total through its last period, since
    # periods inside one hour fold together.
    in_first_hour = [
        point
        for point in points
        if point.end.replace(minute=0, second=0, microsecond=0) == first_period_bucket
    ]
    assert rows[1]["sum"] == pytest.approx(in_first_hour[-1].consumed)
    assert rows[1]["sum"] > 0, "its usage must survive"
    assert rows[0]["start"] < rows[1]["start"], "the anchor sits before it"


def test_every_series_declares_its_published_total() -> None:
    """Without this mapping a series would silently never be backfilled."""
    for spec in SERIES:
        assert spec.key in PUBLISHED_ATTR, f"{spec.key} has no published attribute"


def test_published_totals_match_the_snapshot_fields() -> None:
    snapshot = make_snapshot(with_gas=True)
    for key, attr in PUBLISHED_ATTR.items():
        assert hasattr(snapshot, attr), f"{key} points at a missing attribute {attr}"
        assert published_total(snapshot, key) is not None


def test_every_series_maps_to_a_real_sensor() -> None:
    """Guards against a series key drifting away from its sensor description."""
    keys = {description.key for description in SENSOR_DESCRIPTIONS}
    for spec in SERIES:
        assert spec.key in keys, f"{spec.key} has no sensor"


# --- the import --------------------------------------------------------------


async def test_first_setup_imports_the_available_history(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """The reason this exists: days before install must not stay empty."""
    await _setup(hass, make_snapshot(with_gas=True))

    electricity = await _wait_for_rows(
        hass, recorder_mock, "sensor.umeter_nl_gouda_electricity_consumption"
    )
    assert len(electricity) >= 2, "expected one baseline plus at least one period"
    assert electricity[0]["sum"] == pytest.approx(0.0)
    assert electricity[-1]["sum"] > 0, "consumed history must be non-zero"
    assert electricity[-1]["state"] == pytest.approx(10898.55)

    gas = await _wait_for_rows(
        hass, recorder_mock, "sensor.umeter_nl_gouda_gas_consumption"
    )
    assert gas, "gas history must be imported too"
    assert gas[-1]["state"] == pytest.approx(3122.65)


async def test_a_second_setup_does_not_import_again(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """Re-importing on every restart would keep rewriting the recorder's work."""
    entry = await _setup(hass, make_snapshot(with_gas=True))
    await recorder_mock.async_block_till_done()
    first = await _rows(hass, "sensor.umeter_nl_gouda_electricity_consumption")
    assert first

    # Same entry set up again, which is what a restart does.
    await _async_backfill_once(hass, entry, entry.runtime_data)
    await recorder_mock.async_block_till_done()

    assert await _rows(hass, "sensor.umeter_nl_gouda_electricity_consumption") == first


async def test_series_that_already_have_rows_are_left_alone(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """The guard that makes a retry safe: existing rows win over a re-import."""
    entry = await _setup(hass, make_snapshot(with_gas=True))
    await recorder_mock.async_block_till_done()
    before = await _rows(hass, "sensor.umeter_nl_gouda_electricity_consumption")

    result = await async_backfill_statistics(hass, entry, make_snapshot(with_gas=True))
    await recorder_mock.async_block_till_done()

    # Every series already had rows, so nothing was written even though the attempt
    # was meaningful.
    assert result.imported == {}
    assert result.complete is True
    assert await _rows(hass, "sensor.umeter_nl_gouda_electricity_consumption") == before


async def test_setup_survives_a_missing_recorder(hass, enable_custom_integrations) -> None:
    """No recorder is a reason to skip, never a reason to fail the entry."""
    entry = await _setup(hass, make_snapshot(with_gas=True))

    assert entry.state.name == "LOADED"


async def test_unavailable_recorder_is_reported_as_retryable(
    hass, enable_custom_integrations
) -> None:
    entry = await _setup(hass, make_snapshot())
    _, addresses = parse_customer(load_fixture("customer.json"))

    with pytest.raises(StatisticsUnavailable):
        await async_backfill_statistics(hass, entry, make_snapshot())


async def test_unknown_series_key_is_skipped(hass, enable_custom_integrations) -> None:
    entry = await _setup(hass, make_snapshot())

    assert find_entity_id(hass, entry, "not_a_sensor_key") is None


async def test_a_pending_series_keeps_the_backfill_open(
    hass, enable_custom_integrations
) -> None:
    """A series that could not be resolved must not finish the whole entry."""
    entry = await _setup(hass, make_snapshot())

    nothing = BackfillResult(imported={}, pending=("gas_consumption",))
    with patch(
        "custom_components.umeter.async_backfill_statistics",
        AsyncMock(return_value=nothing),
    ) as backfill:
        await _async_backfill_once(hass, entry, entry.runtime_data)
        await _async_backfill_once(hass, entry, entry.runtime_data)

    assert backfill.await_count == 2, "an empty attempt must be retried"


async def test_an_unavailable_recorder_is_retried(hass, enable_custom_integrations) -> None:
    """The marker has to stay unset when the recorder simply was not ready."""
    entry = await _setup(hass, make_snapshot())

    with patch(
        "custom_components.umeter.async_backfill_statistics",
        AsyncMock(side_effect=StatisticsUnavailable("not running")),
    ) as backfill:
        await _async_backfill_once(hass, entry, entry.runtime_data)
        await _async_backfill_once(hass, entry, entry.runtime_data)

    assert backfill.await_count == 2


async def test_a_transient_gas_failure_leaves_gas_pending(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """Gas history must not be written off because its first fetch failed.

    The gas P4 call is allowed to fail and degrade to "no gas" for the live sensors.
    The backfill has to keep that series open, or the gas history is never imported.
    """
    snapshot = replace(make_snapshot(with_gas=True), gas_payload=None, gas_total=None)
    assert snapshot.address.has_gas is True

    entry = await _setup(hass, snapshot)
    electricity = await _wait_for_rows(
        hass, recorder_mock, "sensor.umeter_nl_gouda_electricity_consumption"
    )
    assert electricity, "electricity must still be imported"
    assert await _rows(hass, "sensor.umeter_nl_gouda_gas_consumption") == []

    await _settle(hass, recorder_mock)
    assert (await _stored_marker(hass, entry)).get("statistics_backfilled") is None


async def test_an_account_without_gas_settles(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """No gas meter is a resolved state, not an unfinished one."""
    snapshot = make_snapshot()
    assert snapshot.address.has_gas is False

    entry = await _setup(hass, snapshot)
    await _wait_for_rows(
        hass, recorder_mock, "sensor.umeter_nl_gouda_electricity_consumption"
    )

    assert (await _wait_for_marker(hass, recorder_mock, entry)).get(
        "statistics_backfilled"
    ) is True


async def test_a_corrected_total_is_not_backfilled(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """A monotonic correction makes the raw series disagree with the entity.

    Importing the raw points would leave the statistics below the published state and
    the recorder's next compile would count the difference again as consumption that
    never happened, so that series is left alone instead.
    """
    raw = make_snapshot()
    corrected = replace(raw, electricity_consumption_total=raw.electricity_consumption_total + 5.0)
    assert published_total(corrected, "electricity_consumption") != pytest.approx(
        published_total(raw, "electricity_consumption")
    )

    entry = await _setup(hass, corrected)
    await hass.async_block_till_done()
    await recorder_mock.async_block_till_done()

    assert await _rows(hass, "sensor.umeter_nl_gouda_electricity_consumption") == []
    result = await async_backfill_statistics(hass, entry, corrected)
    assert "electricity_consumption" in result.pending
    await _settle(hass, recorder_mock)
    assert (await _stored_marker(hass, entry)).get("statistics_backfilled") is None


async def test_a_counter_the_meter_never_reports_settles(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """One tariff present, the other absent: the absent one must not retry forever.

    _has_return() creates all three return entities as soon as the combined total
    exists, and _combine() allows that total with a single tariff counter - so the
    per-tariff entity exists while its own total is None.
    """
    snapshot = replace(make_snapshot(), electricity_return_peak=None)
    assert published_total(snapshot, "electricity_return") is not None
    assert published_total(snapshot, "electricity_return_peak") is None

    entry = await _setup(hass, snapshot)
    # The entity still exists, which is what made this retry forever.
    assert find_entity_id(hass, entry, "electricity_return_peak") is not None
    result = await async_backfill_statistics(hass, entry, snapshot)

    assert "electricity_return_peak" not in result.pending
    assert result.complete is True
    assert (await _wait_for_marker(hass, recorder_mock, entry)).get(
        "statistics_backfilled"
    ) is True


async def test_absent_return_sensors_settle(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """A meter that reports no production has no return entities - that is settled.

    Otherwise the entry would retry forever on series whose sensor cannot exist.
    """
    snapshot = replace(
        make_snapshot(),
        electricity_return_total=None,
        electricity_return_peak=None,
        electricity_return_off_peak=None,
    )
    assert published_total(snapshot, "electricity_return") is None

    entry = await _setup(hass, snapshot)
    await _wait_for_rows(
        hass, recorder_mock, "sensor.umeter_nl_gouda_electricity_consumption"
    )

    assert (await _wait_for_marker(hass, recorder_mock, entry)).get(
        "statistics_backfilled"
    ) is True


async def test_existing_statistics_settle_before_payload_checks(
    recorder_mock, enable_custom_integrations, hass
) -> None:
    """An install that already has history is finished, whatever this poll returned.

    Checking the payload first made a corrected total retry forever on an install
    whose statistics were already recorded.
    """
    entry = await _setup(hass, make_snapshot())
    await _wait_for_rows(
        hass, recorder_mock, "sensor.umeter_nl_gouda_electricity_consumption"
    )

    corrected = replace(
        make_snapshot(),
        electricity_consumption_total=make_snapshot().electricity_consumption_total + 5.0,
    )
    result = await async_backfill_statistics(hass, entry, corrected)

    assert "electricity_consumption" not in result.pending
    assert result.complete is True


async def test_an_unusable_payload_is_not_treated_as_done(
    hass, enable_custom_integrations
) -> None:
    """A payload with no usable periods must be retried, not written off."""
    snapshot = replace(make_snapshot(), electricity_payload={"beginReadings": {}})
    entry = await _setup(hass, snapshot)
    with (
        patch("custom_components.umeter.backfill.get_instance") as instance,
        patch(
            "custom_components.umeter.backfill._has_statistics",
            AsyncMock(return_value=False),
        ),
    ):
        instance.return_value.is_running = True
        result = await async_backfill_statistics(hass, entry, snapshot)

    assert "electricity_consumption" in result.pending
    assert result.complete is False


async def test_a_completed_attempt_is_recorded(hass, enable_custom_integrations) -> None:
    """Once it examined series, a restart must not repeat the work."""
    entry = await _setup(hass, make_snapshot())

    done = BackfillResult(imported={"sensor.x": 3}, pending=())
    with patch(
        "custom_components.umeter.async_backfill_statistics",
        AsyncMock(return_value=done),
    ) as backfill:
        await _async_backfill_once(hass, entry, entry.runtime_data)
        await _async_backfill_once(hass, entry, entry.runtime_data)

    assert backfill.await_count == 1, "the store marker must stop a second attempt"