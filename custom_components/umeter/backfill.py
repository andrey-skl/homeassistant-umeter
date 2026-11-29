"""Import the history umeter.nl already has into long-term statistics.

A fresh install leaves the Energy dashboard empty for the days before the sensor
existed, because Home Assistant statistics begin at entity creation and a sensor
cannot fill in its own past. The API, however, returns a window of daily periods
(8 days are requested, about 7 come back) and those periods carry real per-day
deltas.

So on first setup this module rebuilds one statistics row per period and imports
it against the existing entities. Home Assistant supports importing into an
entity-backed statistic id through
``homeassistant.components.recorder.statistics.async_import_statistics``: the
statistic_id must be a valid entity_id and the metadata source must be
``recorder``.

Only the first setup does this, and only for series that have no rows yet —
re-importing on every restart would keep overwriting the recorder's own work.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.const import DOMAIN as RECORDER_DOMAIN
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.components.recorder.statistics import (
    async_import_statistics,
    get_last_statistics,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy, UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter, VolumeConverter

from .client import ReadingPoint, UmeterSnapshot, reading_series

_LOGGER = logging.getLogger(__name__)


class StatisticsUnavailable(Exception):
    """The recorder cannot take an import right now; retry on the next start."""


@dataclass(frozen=True, slots=True)
class SeriesSpec:
    """Which counters feed which sensor, and in which unit."""

    key: str
    counters: tuple[str, ...]
    unit_of_measurement: str
    unit_class: str
    gas: bool = False


# Keys must match the sensor description keys in sensor.py; a test asserts that.
SERIES: tuple[SeriesSpec, ...] = (
    SeriesSpec(
        key="electricity_consumption",
        counters=("r181", "r182"),
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
    ),
    SeriesSpec(
        key="electricity_consumption_peak",
        counters=("r182",),
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
    ),
    SeriesSpec(
        key="electricity_consumption_off_peak",
        counters=("r181",),
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
    ),
    SeriesSpec(
        key="electricity_return",
        counters=("r281", "r282"),
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
    ),
    SeriesSpec(
        key="electricity_return_peak",
        counters=("r282",),
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
    ),
    SeriesSpec(
        key="electricity_return_off_peak",
        counters=("r281",),
        unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        unit_class=EnergyConverter.UNIT_CLASS,
    ),
    SeriesSpec(
        key="gas_consumption",
        counters=("r180",),
        unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        unit_class=VolumeConverter.UNIT_CLASS,
        gas=True,
    ),
)


@dataclass(frozen=True, slots=True)
class BackfillResult:
    """Which series were resolved, and which still need another attempt.

    Per-series rather than per-entry on purpose: a transient gas failure on the very
    first poll must not mark gas history as finished, or it is never imported.
    """

    imported: dict[str, int]
    pending: tuple[str, ...] = ()

    @property
    def complete(self) -> bool:
        """Whether every series is resolved: imported, already recorded, or absent."""
        return not self.pending


def build_statistics_rows(points: tuple[ReadingPoint, ...]) -> list[dict[str, Any]]:
    """Turn a reading series into hourly statistics rows, with a zero baseline.

    Home Assistant requires every statistics timestamp to be the top of an hour, so
    sub-hourly periods (the API answers with 15-minute rows for short windows) are
    folded into their hour: the last point in the hour wins, since it carries the
    cumulative state and total at that hour's end.

    The baseline row at the window start is what makes the first period visible: the
    dashboard shows usage as the difference between consecutive sums, so a series
    starting at a real value has nothing to be measured against.
    """
    if not points:
        return []

    hourly: dict[datetime, ReadingPoint] = {}
    for point in points:
        # Bucket by the period's own start hour: a statistics row is timestamped at
        # the start of the hour it describes and carries the cumulative value at the
        # end of it. Bucketing on `end` shifts every period forward - a daily 1
        # September period would be written at 2 September.
        bucket = point.start.replace(minute=0, second=0, microsecond=0)
        hourly[bucket] = point  # later points in the same hour supersede earlier

    first = points[0]
    baseline_start = first.start.replace(minute=0, second=0, microsecond=0)

    # If the first period ends inside the baseline hour, that hour cannot hold both the
    # zero anchor and the period's own usage. Move the anchor an hour back instead of
    # dropping the period: otherwise its consumption is attributed to a later hour.
    if any(bucket <= baseline_start for bucket in hourly):
        baseline_start -= timedelta(hours=1)

    rows: list[dict[str, Any]] = [
        {
            "start": baseline_start,
            "state": round(first.state - first.consumed, 3),
            "sum": 0.0,
        }
    ]
    for bucket in sorted(hourly):
        point = hourly[bucket]
        if bucket <= baseline_start:
            continue
        rows.append({"start": bucket, "state": point.state, "sum": point.consumed})

    # One row per UTC instant, keeping the later (more complete) reading: the API
    # answers with daily periods across an 8-day window, but a shorter window comes
    # back hourly or per 15 minutes, and across a DST fall-back two wall hours share
    # one UTC instant. Duplicate starts would make the recorder reject the batch.
    unique: dict[datetime, dict[str, Any]] = {}
    for row in rows:
        unique[dt_util.as_utc(row["start"])] = row
    return list(unique.values())


def find_entity_id(hass: HomeAssistant, entry: ConfigEntry, key: str) -> str | None:
    """Resolve a sensor's entity id from the registry by its unique_id.

    Entity ids are generated from the device name, so they cannot be derived from
    the description key; the registry is the authority.
    """
    registry = er.async_get(hass)
    suffix = f"_{key}"
    for item in er.async_entries_for_config_entry(registry, entry.entry_id):
        if item.domain == "sensor" and (item.unique_id or "").endswith(suffix):
            return item.entity_id
    return None


# Which snapshot attribute publishes the cumulative total for each series. Explicit
# rather than derived: the sub-counters publish ``..._peak`` / ``..._off_peak`` while
# the combined ones publish ``..._total``. A test asserts this covers every series.
PUBLISHED_ATTR: dict[str, str] = {
    "electricity_consumption": "electricity_consumption_total",
    "electricity_consumption_peak": "electricity_consumption_peak",
    "electricity_consumption_off_peak": "electricity_consumption_off_peak",
    "electricity_return": "electricity_return_total",
    "electricity_return_peak": "electricity_return_peak",
    "electricity_return_off_peak": "electricity_return_off_peak",
    "gas_consumption": "gas_total",
}


def published_total(snapshot: UmeterSnapshot, key: str) -> float | None:
    """The cumulative total the sensor actually publishes for a series.

    This can differ from what the raw payload rebuilds: the coordinator keeps totals
    monotonic across restarts and grid-operator corrections, so the published value
    may exceed the raw one. Backfilling raw points then would leave the imported
    state below what the entity reports, and the recorder's next compile would count
    the difference again as consumption that never happened.
    """
    attr = PUBLISHED_ATTR.get(key)
    return getattr(snapshot, attr, None) if attr else None


async def _has_statistics(hass: HomeAssistant, statistic_id: str) -> bool:
    """Whether the statistic already has rows, i.e. has been recorded before."""
    try:
        last = await hass.async_add_executor_job(
            get_last_statistics, hass, 1, statistic_id, False, {"state"}
        )
    except Exception as err:  # recorder not ready, database busy, ...
        raise StatisticsUnavailable(str(err)) from err
    return bool(last.get(statistic_id))


async def async_backfill_statistics(
    hass: HomeAssistant, entry: ConfigEntry, snapshot: UmeterSnapshot
) -> BackfillResult:
    """Import every returned period for each series that has no history yet.

    Raises ``StatisticsUnavailable`` when the recorder cannot accept an import, so
    the caller can retry on a later start rather than marking the work done.
    """
    try:
        recorder = get_instance(hass)
    except KeyError as err:
        raise StatisticsUnavailable("recorder is not set up") from err
    if not recorder.is_running:
        raise StatisticsUnavailable("recorder is not running")

    imported: dict[str, int] = {}
    pending: list[str] = []
    for spec in SERIES:
        total = published_total(snapshot, spec.key)
        if total is None and spec.gas and snapshot.address.has_gas:
            # A gas meter exists but this poll produced no reading for it: transient.
            pending.append(spec.key)
            _LOGGER.debug("gas meter present but no reading yet, will retry")
            continue
        if total is None:
            # This counter is not reported for this meter at all - a single-tariff
            # connection has a combined return total but no per-tariff one. Nothing to
            # backfill, and nothing to retry.
            continue

        entity_id = find_entity_id(hass, entry, spec.key)
        if entity_id is None:
            # A reported counter with no entity is a real gap worth retrying.
            pending.append(spec.key)
            _LOGGER.debug("no entity for %s though a total is published, will retry", spec.key)
            continue
        if spec.gas and not snapshot.address.has_gas:
            continue
        if await _has_statistics(hass, entity_id):
            # Already recorded. Checked before the payload, so an install that has
            # history is finished even when this poll's payload cannot be used.
            _LOGGER.debug("statistics for %s already exist, not importing", entity_id)
            continue
        payload = snapshot.gas_payload if spec.gas else snapshot.electricity_payload
        if payload is None:
            # A transient gas/history fetch failure: leave it unfinished so a later
            # start imports it instead of the entry being marked done without it.
            pending.append(spec.key)
            _LOGGER.debug("no payload for %s yet, will retry", spec.key)
            continue
        points = reading_series(payload, spec.counters)
        rows = build_statistics_rows(points)
        if not rows:
            # The payload parsed but carries no usable periods. That is not an
            # answer, it is a payload we could not use, so retry it later.
            pending.append(spec.key)
            _LOGGER.debug("no usable periods in %s payload yet, will retry", spec.key)
            continue

        expected = published_total(snapshot, spec.key)
        if (
            expected is None
            or abs(points[-1].state - expected) > 0.001
        ):
            # A monotonic correction (or a stale payload) means the raw series no
            # longer agrees with what the entity publishes. Importing it would put
            # the statistics below the entity state and double count the difference,
            # so leave this series alone.
            pending.append(spec.key)
            _LOGGER.debug(
                "series %s rebuilds to %s but %s is published; not backfilling it",
                spec.key,
                points[-1].state,
                expected,
            )
            continue
        async_import_statistics(
            hass,
            {
                "statistic_id": entity_id,
                "source": RECORDER_DOMAIN,
                "name": None,
                "unit_of_measurement": spec.unit_of_measurement,
                "unit_class": spec.unit_class,
                "has_mean": False,
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
            },
            rows,
        )
        imported[entity_id] = len(rows)
        _LOGGER.info(
            "Imported %s history rows for %s through %s",
            len(rows),
            entity_id,
            points[-1].end.isoformat(),
        )

    if imported:
        # async_import_statistics only enqueues the work; wait for the recorder to
        # commit it before the caller records the backfill as done. Otherwise a queue
        # or database failure between the two leaves a marker with no history behind
        # it, and the marker is what stops a retry.
        await recorder.async_block_till_done()

    return BackfillResult(imported=imported, pending=tuple(pending))