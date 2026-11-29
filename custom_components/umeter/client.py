"""Async client for the undocumented umeter.nl web API.

This module deliberately has no Home Assistant imports so that it can be
tested (and reused) without a Home Assistant installation.

What is known about the API (reverse engineered, no official documentation):

* Authentication: ``POST https://auth.umeter.nl/token``, form encoded, with
  ``grant_type=password&username=<user>&password=<pass>``. The reply contains
  ``access_token``, ``expires_in``, ``refresh_token`` and the account id.
  All other calls use ``Authorization: Bearer <access_token>``.
* ``GET https://app.umeter.nl/api/customer`` returns the account with its
  addresses, the electricity EAN and the contracted tariffs.
* ``GET https://app.umeter.nl/api/P4/{ean}/{from}/{to}?explain=false`` returns
  ``beginReadings`` (absolute meter readings at ``beginReadingsDate``) and
  ``aData``, a list of ``dateFrom``/``dateTo`` periods with *delta* usage
  values. Period length depends on the requested span: up to 24 hours gives
  15 minute values, up to 4 days hourly values, 5 days or more daily values.
* ``GET https://mp.umeter.nl/api/MP/LastDayRequests?eanId=<ean>&number=<n>``
  returns bookkeeping about the day requests that umeter.nl sent to the grid
  operator. Its contents are not modelled by the Java reference
  implementation and are not needed for the meter readings.
* Gas is a second metering point on the same address. Its EAN lives in
  ``addresses[].gEan.ean``, and the same ``/api/P4/`` endpoint returns the gas
  series when that EAN is used, with counter ``r180`` instead of the electricity
  ``r181``/``r182``/``r281``/``r282`` and hourly periods.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Mapping
from zoneinfo import ZoneInfo

import aiohttp

from .const import (
    API_BASE_URL,
    AUTH_URL,
    METERING_POINT_BASE_URL,
    REQUEST_TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)

USER_AGENT = "homeassistant-umeter/0.3.0"
LOCAL_TZ = ZoneInfo("Europe/Amsterdam")

# Refresh the token a minute before it expires.
TOKEN_EXPIRY_MARGIN = 60

PERIOD_FORMAT = "%Y-%m-%d %H:%M:%S"
REQUEST_DATE_FORMAT = "%Y%m%d"


class UmeterError(Exception):
    """Base error for this client."""


class UmeterAuthError(UmeterError):
    """The supplied credentials were rejected (or the token is invalid)."""


class UmeterConnectionError(UmeterError):
    """The umeter.nl servers could not be reached."""


class UmeterResponseError(UmeterError):
    """The server replied with something we cannot use."""


class UmeterNoMetersError(UmeterError):
    """The account has no electricity meter attached."""


# ---------------------------------------------------------------------------
# parsing helpers
# ---------------------------------------------------------------------------


def _as_float(value: Any) -> float | None:
    """Return value as float, or None when it is not a usable number."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value.strip().replace(",", "."))
        except ValueError:
            return None
    return None


def _as_mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def parse_period_timestamp(value: Any) -> datetime | None:
    """Parse an ``YYYY-MM-DD HH:MM:SS`` timestamp as Europe/Amsterdam time."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value.strip(), PERIOD_FORMAT).replace(tzinfo=LOCAL_TZ)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# data model
# ---------------------------------------------------------------------------


@dataclass(slots=True, frozen=True)
class UmeterAddress:
    """One metering point (address) of an umeter.nl account."""

    account_id: str
    ean: str
    street: str | None = None
    city: str | None = None
    price_peak: float | None = None
    price_off_peak: float | None = None
    flat_fee: float | None = None
    # The portal keeps a separate EAN for the gas meter on the same address. Gas
    # readings use the same /api/P4/ endpoint, just with this EAN, and the counter
    # comes back as r180 instead of r181/r182/r281/r282.
    gas_ean: str | None = None
    gas_status: str | None = None

    @property
    def has_gas(self) -> bool:
        """Whether this address has a gas meter attached in the portal."""
        return bool(self.gas_ean)

    @property
    def label(self) -> str:
        """Human readable label for the metering point."""
        if self.city:
            return f"umeter.nl {self.city}"
        return f"umeter.nl {self.ean[-6:]}"


@dataclass(slots=True, frozen=True)
class UmeterSnapshot:
    """Everything we know after one successful poll."""

    address: UmeterAddress
    fetched_at: datetime

    begin_date: str | None = None
    period_start: datetime | None = None
    period_end: datetime | None = None
    interval_count: int = 0

    # Cumulative meter readings in kWh, derived from beginReadings plus the
    # sum of the per-period deltas.
    electricity_consumption_total: float | None = None
    electricity_consumption_peak: float | None = None
    electricity_consumption_off_peak: float | None = None
    electricity_return_total: float | None = None
    electricity_return_peak: float | None = None
    electricity_return_off_peak: float | None = None

    # Cumulative gas reading in m3, only present when the API exposes one.
    gas_total: float | None = None
    gas_source: str | None = None

    # The raw P4 payloads, kept so a first-setup backfill can rebuild the
    # per-period series without a second fetch. Diagnostics publish explicit
    # fields, so these are never dumped as-is.
    electricity_payload: Any = None
    gas_payload: Any = None


@dataclass(slots=True, frozen=True)
class MeterReading:
    """Absolute counter values (kWh) plus the deltas that led to them."""

    begin: float | None
    delta: float | None

    @property
    def total(self) -> float | None:
        """Return the cumulative reading, or None when there is no begin value."""
        if self.begin is None:
            return None
        if self.delta is None:
            return round(self.begin, 3)
        return round(self.begin + self.delta, 3)


def _sum_usage(intervals: list[Mapping[str, Any]], key: str) -> float | None:
    """Sum one counter over all periods; None when no period carries it."""
    total = 0.0
    seen = False
    for interval in intervals:
        usage = interval.get("usage")
        if not isinstance(usage, Mapping):
            continue
        value = _as_float(usage.get(key))
        if value is None:
            continue
        total += value
        seen = True
    return round(total, 3) if seen else None


def parse_customer(payload: Any) -> tuple[str, list[UmeterAddress]]:
    """Parse ``/api/customer`` into an account id and a list of addresses."""
    if not isinstance(payload, Mapping):
        raise UmeterResponseError("customer response is not a JSON object")

    account_id = payload.get("id")
    if not isinstance(account_id, str) or not account_id:
        raise UmeterResponseError("customer response has no account id")

    addresses: list[UmeterAddress] = []
    for raw in payload.get("addresses") or []:
        raw = _as_mapping(raw)
        ean_block = _as_mapping(raw.get("eEan"))
        ean = ean_block.get("ean") or raw.get("ean")
        if not isinstance(ean, str) or not ean:
            continue
        # The gas meter lives on the same address under its own EAN; dropping this
        # is what made gas invisible before.
        gas_block = _as_mapping(raw.get("gEan"))
        gas_ean = gas_block.get("ean")
        addresses.append(
            UmeterAddress(
                account_id=account_id,
                ean=ean,
                street=raw.get("street") if isinstance(raw.get("street"), str) else None,
                city=raw.get("city") if isinstance(raw.get("city"), str) else None,
                price_peak=_as_float(ean_block.get("pricePeak")),
                price_off_peak=_as_float(ean_block.get("priceOffPeak")),
                flat_fee=_as_float(ean_block.get("flatFee")),
                gas_ean=gas_ean if isinstance(gas_ean, str) and gas_ean else None,
                gas_status=(
                    gas_block.get("status") if isinstance(gas_block.get("status"), str) else None
                ),
            )
        )

    if not addresses:
        raise UmeterNoMetersError("account has no electricity EAN")
    return account_id, addresses


def parse_p4_periods(payload: Any) -> list[Mapping[str, Any]]:
    """Return the usable period entries from a ``/api/P4`` response."""
    if not isinstance(payload, Mapping):
        raise UmeterResponseError("P4 response is not a JSON object")
    periods = payload.get("aData")
    if not isinstance(periods, list):
        return []
    return [period for period in periods if isinstance(period, Mapping)]


@dataclass(slots=True, frozen=True)
class ReadingPoint:
    """One period of a cumulative counter, and the reading at its end.

    ``state`` is the absolute meter reading at ``end`` (begin plus every delta up
    to and including this period); ``consumed`` is the sum of the deltas since the
    window start, which is what a statistics ``sum`` wants.
    """

    start: datetime
    end: datetime
    state: float
    consumed: float


def reading_series(payload: Any, counters: tuple[str, ...]) -> tuple[ReadingPoint, ...]:
    """Build the per-period cumulative series for one set of counters.

    The API returns an absolute reading at the window start plus per-period
    deltas. Reconstructing the series is what makes a backfill into long-term
    statistics possible: the dashboard wants one point per period, not just the
    final total.
    """
    begin_block = _as_mapping(_as_mapping(payload).get("beginReadings"))
    begin = 0.0
    seen_begin = False
    for counter in counters:
        value = _as_float(begin_block.get(counter))
        if value is not None:
            begin += value
            seen_begin = True
    if not seen_begin:
        return ()

    points: list[ReadingPoint] = []
    state = begin
    consumed = 0.0
    for period in parse_p4_periods(payload):
        start = parse_period_timestamp(period.get("dateFrom"))
        end = parse_period_timestamp(period.get("dateTo"))
        if start is None or end is None:
            continue
        usage = _as_mapping(period.get("usage"))
        delta = 0.0
        for counter in counters:
            value = _as_float(usage.get(counter))
            if value is not None:
                delta += value
        state += delta
        consumed += delta
        points.append(
            ReadingPoint(
                start=start,
                end=end,
                state=round(state, 3),
                consumed=round(consumed, 3),
            )
        )
    return tuple(points)


def readings_from_p4(payload: Any) -> dict[str, MeterReading]:
    """Derive the cumulative electricity readings from a P4 payload."""
    begin = _as_mapping(_as_mapping(payload).get("beginReadings"))
    periods = parse_p4_periods(payload)

    def build(key: str) -> MeterReading:
        return MeterReading(
            begin=_as_float(begin.get(key)),
            delta=_sum_usage(periods, key),
        )

    return {
        "consumption_peak": build("r182"),
        "consumption_off_peak": build("r181"),
        "return_peak": build("r282"),
        "return_off_peak": build("r281"),
    }


# --- gas -------------------------------------------------------------------
#
# Gas is a *separate metering point*, not a field on the electricity payload: the
# address carries its own gas EAN (gEan), and the same /api/P4/ endpoint returns
# gas when that EAN is used. The counter is r180 instead of the electricity
# r181/r182/r281/r282, and periods are hourly rather than 15-minute.
#
# Verified in the portal SPA at my.umeter.nl, which builds
# [baseUrl, "api/P4/", gasEan, "/", from, "/", to] and renders
# beginReadings.r180 and aData[].usage.r180 with a "CONSUMPTION (m3)" header.
# The Java reference implementation (bertrik/umeter-api) models no gas at all,
# which is why this was previously believed absent.

GAS_COUNTER_KEY = "r180"


def gas_readings_from_p4(payload: Any) -> MeterReading:
    """Derive the cumulative gas reading in m3 from a gas P4 payload."""
    begin = _as_mapping(_as_mapping(payload).get("beginReadings"))
    periods = parse_p4_periods(payload)
    return MeterReading(
        begin=_as_float(begin.get(GAS_COUNTER_KEY)),
        delta=_sum_usage(periods, GAS_COUNTER_KEY),
    )


def gas_end_reading(payload: Any) -> float | None:
    """Return the endReadings.r180 total the portal also sends, for cross-checks."""
    end = _as_mapping(_as_mapping(payload).get("endReadings"))
    return _as_float(end.get(GAS_COUNTER_KEY))


def select_address(customer_payload: Any, ean: str) -> UmeterAddress | None:
    """Return the live address for ``ean`` from a customer payload.

    The config entry only persists the electricity EAN, so an address rebuilt
    from it carries no gas EAN and no tariffs. Every poll fetches the customer
    payload anyway, so the address used for the poll is taken from there: that
    is the only place gEan, pricePeak and priceOffPeak actually live, and it
    stays correct when the portal changes without a reload.
    """
    try:
        _, addresses = parse_customer(customer_payload)
    except UmeterError:
        return None
    for candidate in addresses:
        if candidate.ean == ean:
            return candidate
    return None


def build_snapshot(
    address: UmeterAddress,
    customer_payload: Any,
    p4_payload: Any,
    metering_point_payload: Any = None,
    now: datetime | None = None,
    *,
    gas_p4_payload: Any = None,
) -> UmeterSnapshot:
    """Combine the raw payloads into one snapshot.

    ``gas_p4_payload`` is keyword-only and appended last on purpose: it was briefly
    inserted before ``now``, which would have fed a caller's positional timestamp
    into the gas parser and replaced its snapshot time with the wall clock.
    """
    now = now or datetime.now(LOCAL_TZ)
    periods = parse_p4_periods(p4_payload)
    readings = readings_from_p4(p4_payload)

    period_start = parse_period_timestamp(periods[0].get("dateFrom")) if periods else None
    period_end = parse_period_timestamp(periods[-1].get("dateTo")) if periods else None

    gas_total = None
    gas_source = None
    if gas_p4_payload is not None:
        # Gas parsing must never abort the electricity update: an unusable gas
        # payload means "no gas this poll", not "the whole poll failed".
        try:
            gas_total = gas_readings_from_p4(gas_p4_payload).total
        except UmeterError as err:
            _LOGGER.debug("ignoring unreadable gas payload: %s", err)
            gas_total = None
        if gas_total is not None:
            gas_source = f"p4:{GAS_COUNTER_KEY}"

    return UmeterSnapshot(
        address=address,
        fetched_at=now,
        begin_date=(
            _as_mapping(p4_payload).get("beginReadingsDate")
            if isinstance(_as_mapping(p4_payload).get("beginReadingsDate"), str)
            else None
        ),
        period_start=period_start,
        period_end=period_end,
        interval_count=len(periods),
        electricity_consumption_total=_combine(
            readings["consumption_peak"].total,
            readings["consumption_off_peak"].total,
        ),
        electricity_consumption_peak=readings["consumption_peak"].total,
        electricity_consumption_off_peak=readings["consumption_off_peak"].total,
        electricity_return_total=_combine(
            readings["return_peak"].total,
            readings["return_off_peak"].total,
        ),
        electricity_return_peak=readings["return_peak"].total,
        electricity_return_off_peak=readings["return_off_peak"].total,
        gas_total=gas_total,
        gas_source=gas_source,
        electricity_payload=p4_payload,
        gas_payload=gas_p4_payload,
    )


def _combine(*values: float | None) -> float | None:
    known = [value for value in values if value is not None]
    if not known:
        return None
    return round(sum(known), 3)


# ---------------------------------------------------------------------------
# HTTP client
# ---------------------------------------------------------------------------


class UmeterClient:
    """Small client for the umeter.nl API with token caching."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        *,
        username: str,
        password: str,
        auth_url: str = AUTH_URL,
        api_base_url: str = API_BASE_URL,
        metering_point_base_url: str = METERING_POINT_BASE_URL,
        timeout: float = REQUEST_TIMEOUT,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._auth_url = auth_url
        self._api_base_url = api_base_url.rstrip("/")
        self._metering_point_base_url = metering_point_base_url.rstrip("/")
        self._timeout = aiohttp.ClientTimeout(total=timeout)
        self._access_token: str | None = None
        self._token_expires_at: float | None = None

    # -- low level ---------------------------------------------------------

    async def _async_request(
        self,
        method: str,
        url: str,
        *,
        data: Mapping[str, str] | None = None,
        params: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        auth_endpoint: bool = False,
    ) -> Any:
        request_headers = {
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if headers:
            request_headers.update(headers)

        try:
            async with self._session.request(
                method,
                url,
                data=data,
                params=params,
                headers=request_headers,
                timeout=self._timeout,
            ) as response:
                body = await response.text()
                status = response.status
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UmeterConnectionError(f"error talking to {url}: {err}") from err

        if status in (401, 403):
            raise UmeterAuthError(f"{url} returned HTTP {status}")
        if status == 400 and auth_endpoint:
            raise UmeterAuthError("the token endpoint rejected the credentials")
        if status >= 400:
            raise UmeterResponseError(
                f"{url} returned HTTP {status}: {body[:200]}"
            )

        try:
            return json.loads(body)
        except ValueError as err:
            raise UmeterResponseError(f"{url} returned non-JSON content") from err

    async def async_authenticate(self) -> None:
        """Fetch a new access token."""
        payload = await self._async_request(
            "POST",
            self._auth_url,
            data={
                "grant_type": "password",
                "username": self._username,
                "password": self._password,
            },
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            auth_endpoint=True,
        )
        if not isinstance(payload, Mapping):
            raise UmeterResponseError("token response is not a JSON object")

        token = payload.get("access_token")
        if not isinstance(token, str) or not token:
            error = payload.get("error")
            raise UmeterAuthError(f"no access token in response ({error or 'unknown'})")

        self._access_token = token
        expires_in = _as_float(payload.get("expires_in"))
        if expires_in and expires_in > TOKEN_EXPIRY_MARGIN:
            self._token_expires_at = (
                time.monotonic() + expires_in - TOKEN_EXPIRY_MARGIN
            )
        else:
            # Unknown lifetime: rely on the 401 retry instead.
            self._token_expires_at = None

    def _token_is_valid(self) -> bool:
        if not self._access_token:
            return False
        if self._token_expires_at is None:
            return True
        return time.monotonic() < self._token_expires_at

    async def _async_ensure_token(self) -> None:
        if not self._token_is_valid():
            await self.async_authenticate()

    async def _async_authorized_get(
        self, url: str, params: Mapping[str, str] | None = None
    ) -> Any:
        await self._async_ensure_token()
        try:
            return await self._async_request(
                "GET",
                url,
                params=params,
                headers={"Authorization": f"Bearer {self._access_token}"},
            )
        except UmeterAuthError:
            _LOGGER.debug("token rejected by %s, authenticating again", url)
            await self.async_authenticate()
            return await self._async_request(
                "GET",
                url,
                params=params,
                headers={"Authorization": f"Bearer {self._access_token}"},
            )

    # -- API ---------------------------------------------------------------

    async def async_get_customer(self) -> Any:
        """Fetch the account (addresses, EANs, tariffs)."""
        return await self._async_authorized_get(f"{self._api_base_url}/api/customer")

    async def async_get_p4(
        self, ean: str, start: date, end: date
    ) -> Any:
        """Fetch meter readings for [start, end] (both inclusive, local dates)."""
        url = (
            f"{self._api_base_url}/api/P4/{ean}/"
            f"{start.strftime(REQUEST_DATE_FORMAT)}/{end.strftime(REQUEST_DATE_FORMAT)}"
        )
        return await self._async_authorized_get(url, params={"explain": "false"})

    async def async_get_last_day_requests(
        self, ean: str, number: int = 5
    ) -> Any | None:
        """Fetch grid-operator day request bookkeeping (may contain gas)."""
        try:
            return await self._async_authorized_get(
                f"{self._metering_point_base_url}/api/MP/LastDayRequests",
                params={"eanId": ean, "number": str(number)},
            )
        except UmeterAuthError:
            raise
        except UmeterError as err:
            # Purely informational; never fail a poll because of this call.
            _LOGGER.debug("last day requests unavailable: %s", err)
            return None

    async def async_validate(self) -> tuple[str, list[UmeterAddress]]:
        """Log in and fetch the account; used by the config flow."""
        await self.async_authenticate()
        customer = await self.async_get_customer()
        return parse_customer(customer)

    async def async_fetch_snapshot(
        self,
        address: UmeterAddress,
        *,
        lookback_days: int = 8,
        today: date | None = None,
    ) -> UmeterSnapshot:
        """Fetch the customer and readings for one metering point."""
        customer = await self.async_get_customer()
        today = today or datetime.now(LOCAL_TZ).date()
        start = today - timedelta(days=max(lookback_days, 5) - 1)

        # The address rebuilt from the config entry carries only the electricity
        # EAN, so the gas EAN and the tariffs have to come from the live payload.
        live_address = select_address(customer, address.ean) or address

        p4 = await self.async_get_p4(live_address.ean, start, today)
        metering_point = await self.async_get_last_day_requests(live_address.ean)

        # Gas is a second metering point on the same address. A failure here must
        # never take down the electricity poll.
        gas_p4: Any = None
        if live_address.gas_ean:
            try:
                gas_p4 = await self.async_get_p4(live_address.gas_ean, start, today)
            except (UmeterError, aiohttp.ClientError) as err:
                _LOGGER.debug("gas readings unavailable for %s: %s", live_address.label, err)

        snapshot = build_snapshot(
            live_address,
            customer,
            p4,
            metering_point,
            gas_p4_payload=gas_p4,
        )
        if snapshot.interval_count == 0 and snapshot.electricity_consumption_total is None:
            raise UmeterResponseError("P4 response contained no meter readings")
        return snapshot
