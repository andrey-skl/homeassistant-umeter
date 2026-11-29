"""Tests for the umeter.nl API client.

Everything here runs against in-memory fake HTTP responses; no socket is
opened (the Home Assistant test plugin additionally blocks sockets).
"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path

import aiohttp
import pytest

from custom_components.umeter.client import (
    LOCAL_TZ,
    MeterReading,
    UmeterAddress,
    UmeterAuthError,
    UmeterClient,
    UmeterConnectionError,
    UmeterNoMetersError,
    UmeterResponseError,
    build_snapshot,
    gas_end_reading,
    gas_readings_from_p4,
    parse_customer,
)
from custom_components.umeter.totals import merge_monotonic

FIXTURES = Path(__file__).parent / "fixtures"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text())


class FakeResponse:
    """Stand-in for aiohttp's response object."""

    def __init__(self, status: int = 200, payload=None, text: str | None = None):
        self.status = status
        self._payload = payload
        self._text = text

    async def text(self) -> str:
        if self._text is not None:
            return self._text
        return json.dumps(self._payload)

    async def __aenter__(self) -> "FakeResponse":
        return self

    async def __aexit__(self, *exc_info) -> bool:
        return False


class FakeSession:
    """Minimal aiohttp.ClientSession replacement that records requests."""

    def __init__(self, *responses):
        self.calls: list[dict] = []
        self._responses = list(responses)

    def request(self, method: str, url: str, **kwargs):
        self.calls.append({"method": method, "url": url, **kwargs})
        if not self._responses:
            raise AssertionError(f"unexpected request to {url}")
        item = self._responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def calls_to(self, fragment: str) -> list[dict]:
        return [call for call in self.calls if fragment in call["url"]]


def token_response(token: str = "token-1", expires_in: int = 3600) -> FakeResponse:
    return FakeResponse(
        200,
        {
            "access_token": token,
            "expires_in": expires_in,
            "refresh_token": "refresh",
            "token_type": "Bearer",
            "scope": "openid",
            "userName": "user@example.com",
            "accountId": "account-1",
        },
    )


def make_client(session: FakeSession) -> UmeterClient:
    return UmeterClient(session, username="user@example.com", password="secret")


# ---------------------------------------------------------------------------
# authentication
# ---------------------------------------------------------------------------


async def test_login_uses_password_grant() -> None:
    session = FakeSession(token_response())
    client = make_client(session)
    await client.async_authenticate()

    call = session.calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "https://auth.umeter.nl/token"
    assert call["data"] == {
        "grant_type": "password",
        "username": "user@example.com",
        "password": "secret",
    }
    assert call["headers"]["Content-Type"] == "application/x-www-form-urlencoded"


async def test_invalid_credentials_raise_auth_error() -> None:
    session = FakeSession(FakeResponse(400, {"error": "invalid_grant"}))
    client = make_client(session)

    with pytest.raises(UmeterAuthError):
        await client.async_authenticate()


async def test_401_retries_once_with_a_new_token() -> None:
    session = FakeSession(
        token_response("token-1"),
        FakeResponse(401, {"error": "expired"}),
        token_response("token-2"),
        FakeResponse(200, load_fixture("customer.json")),
    )
    client = make_client(session)

    account_id, addresses = await client.async_validate()

    assert account_id == "0a1b2c3d-1111-2222-3333-444455556666"
    assert addresses[0].ean == "871687120000000001"
    assert len(session.calls_to("/token")) == 2
    assert session.calls[-1]["headers"]["Authorization"] == "Bearer token-2"


async def test_rejected_token_twice_raises_auth_error() -> None:
    session = FakeSession(
        token_response("token-1"),
        FakeResponse(401, {"error": "nope"}),
        token_response("token-2"),
        FakeResponse(401, {"error": "still nope"}),
    )
    client = make_client(session)

    with pytest.raises(UmeterAuthError):
        await client.async_get_customer()


async def test_connection_error_is_wrapped() -> None:
    session = FakeSession(aiohttp.ClientConnectionError("unreachable"))
    client = make_client(session)

    with pytest.raises(UmeterConnectionError):
        await client.async_authenticate()


async def test_timeout_is_wrapped() -> None:
    session = FakeSession(TimeoutError())
    client = make_client(session)

    with pytest.raises(UmeterConnectionError):
        await client.async_authenticate()


async def test_non_json_reply_is_a_response_error() -> None:
    session = FakeSession(token_response(), FakeResponse(200, text="<html>login</html>"))
    client = make_client(session)

    with pytest.raises(UmeterResponseError):
        await client.async_get_customer()


async def test_account_without_ean_raises_no_meters() -> None:
    session = FakeSession(
        token_response(), FakeResponse(200, {"id": "account-1", "addresses": []})
    )
    client = make_client(session)

    with pytest.raises(UmeterNoMetersError):
        await client.async_validate()


# ---------------------------------------------------------------------------
# parsing
# ---------------------------------------------------------------------------


async def test_parse_customer_extracts_tariffs() -> None:
    account_id, addresses = parse_customer(load_fixture("customer.json"))

    assert account_id == "0a1b2c3d-1111-2222-3333-444455556666"
    assert addresses[0].price_peak == pytest.approx(0.26119)
    assert addresses[0].price_off_peak == pytest.approx(0.20976)
    assert addresses[0].label == "umeter.nl Gouda"


async def test_meter_reading_total() -> None:
    assert MeterReading(begin=6190.0, delta=2.72).total == pytest.approx(6192.72)
    assert MeterReading(begin=None, delta=2.72).total is None
    assert MeterReading(begin=6190.0, delta=None).total == pytest.approx(6190.0)


async def test_snapshot_derives_cumulative_readings() -> None:
    _, addresses = parse_customer(load_fixture("customer.json"))
    snapshot = build_snapshot(addresses[0], load_fixture("customer.json"), load_fixture("p4.json"))

    # beginReadings + sum of the per-period deltas
    assert snapshot.electricity_consumption_peak == pytest.approx(4708.5)
    assert snapshot.electricity_consumption_off_peak == pytest.approx(6190.05)
    assert snapshot.electricity_consumption_total == pytest.approx(10898.55)
    assert snapshot.electricity_return_peak == pytest.approx(50.1)
    assert snapshot.electricity_return_off_peak == pytest.approx(100.2)
    assert snapshot.electricity_return_total == pytest.approx(150.3)
    assert snapshot.interval_count == 4
    assert snapshot.begin_date == "20260901"
    assert snapshot.period_start == datetime(2026, 9, 1, 0, 0, tzinfo=LOCAL_TZ)
    assert snapshot.gas_total is None


async def test_gas_is_extracted_when_the_api_exposes_a_counter() -> None:
    """Gas is a separate metering point with its own EAN and counter r180.

    Verified against the portal SPA: the gas view calls the same api/P4/ endpoint
    with address.gEan.ean and renders beginReadings.r180 / usage.r180 as m3.
    """
    _, addresses = parse_customer(load_fixture("customer_gas.json"))
    assert addresses[0].gas_ean == "871687130000000009"
    assert addresses[0].has_gas is True

    gas_payload = load_fixture("p4_gas.json")
    reading = gas_readings_from_p4(gas_payload)
    assert reading.begin == pytest.approx(3120.75)
    assert reading.delta == pytest.approx(1.90)  # 0.05 + 0.04 + 0.61 + 1.20
    assert reading.total == pytest.approx(3122.65)

    snapshot = build_snapshot(
        addresses[0],
        load_fixture("customer_gas.json"),
        load_fixture("p4.json"),
        gas_p4_payload=gas_payload,
    )
    assert snapshot.gas_total == pytest.approx(3122.65)
    assert snapshot.gas_source == "p4:r180"


async def test_gas_end_reading_is_available_for_cross_checks() -> None:
    assert gas_end_reading(load_fixture("p4_gas.json")) == pytest.approx(3128.15)


async def test_gas_is_not_invented() -> None:
    """Without a gas EAN there is no gas meter, and no gas value is fabricated."""
    _, addresses = parse_customer(load_fixture("customer.json"))
    assert addresses[0].gas_ean is None
    assert addresses[0].has_gas is False

    snapshot = build_snapshot(
        addresses[0],
        load_fixture("customer.json"),
        load_fixture("p4.json"),
    )
    assert snapshot.gas_total is None
    assert snapshot.gas_source is None


# ---------------------------------------------------------------------------
# full poll
# ---------------------------------------------------------------------------


async def test_fetch_snapshot_requests_the_expected_endpoints() -> None:
    session = FakeSession(
        token_response(),
        FakeResponse(200, load_fixture("customer.json")),
        FakeResponse(200, load_fixture("p4.json")),
        FakeResponse(200, []),
    )
    client = make_client(session)
    _, addresses = parse_customer(load_fixture("customer.json"))

    snapshot = await client.async_fetch_snapshot(addresses[0], lookback_days=8, today=date(2026, 9, 2)
    )

    p4_calls = session.calls_to("/api/P4/")
    assert len(p4_calls) == 1
    assert p4_calls[0]["url"].endswith("/871687120000000001/20260826/20260902")
    assert p4_calls[0]["params"] == {"explain": "false"}
    assert session.calls_to("/api/MP/LastDayRequests")[0]["params"] == {
        "eanId": "871687120000000001",
        "number": "5",
    }
    assert snapshot.electricity_consumption_total == pytest.approx(10898.55)


async def test_fetch_snapshot_requests_the_gas_metering_point() -> None:
    """With a gas EAN on the address, the same endpoint is polled a second time.

    Gas is not a field on the electricity payload: it is a second metering point
    that answers on /api/P4/ with its own EAN and the r180 counter.
    """
    session = FakeSession(
        token_response(),
        FakeResponse(200, load_fixture("customer_gas.json")),
        FakeResponse(200, load_fixture("p4.json")),
        FakeResponse(200, []),
        FakeResponse(200, load_fixture("p4_gas.json")),
    )
    client = make_client(session)
    _, addresses = parse_customer(load_fixture("customer_gas.json"))

    snapshot = await client.async_fetch_snapshot(
        addresses[0], lookback_days=8, today=date(2026, 9, 2)
    )

    p4_calls = session.calls_to("/api/P4/")
    assert len(p4_calls) == 2
    assert p4_calls[0]["url"].endswith("/871687120000000001/20260826/20260902")
    assert p4_calls[1]["url"].endswith("/871687130000000009/20260826/20260902")
    assert snapshot.gas_total == pytest.approx(3122.65)
    assert snapshot.gas_source == "p4:r180"
    # Electricity is unaffected by the extra call.
    assert snapshot.electricity_consumption_total == pytest.approx(10898.55)


async def test_a_failing_gas_fetch_does_not_break_the_electricity_poll() -> None:
    """A gas outage must degrade to 'no gas', never to a failed poll."""
    session = FakeSession(
        token_response(),
        FakeResponse(200, load_fixture("customer_gas.json")),
        FakeResponse(200, load_fixture("p4.json")),
        FakeResponse(200, []),
        FakeResponse(500, {"error": "boom"}),
    )
    client = make_client(session)
    _, addresses = parse_customer(load_fixture("customer_gas.json"))

    snapshot = await client.async_fetch_snapshot(
        addresses[0], lookback_days=8, today=date(2026, 9, 2)
    )

    assert snapshot.gas_total is None
    assert snapshot.electricity_consumption_total == pytest.approx(10898.55)


async def test_gas_is_polled_when_the_entry_only_knows_the_electricity_ean() -> None:
    """The config entry persists only CONF_EAN, so the gas EAN must come from the API.

    coordinator.py rebuilds UmeterAddress(account_id, ean) from entry data on every
    start, which leaves gas_ean None. Gating the gas request on that address meant
    gas never ran in Home Assistant after setup or reload.
    """
    session = FakeSession(
        token_response(),
        FakeResponse(200, load_fixture("customer_gas.json")),
        FakeResponse(200, load_fixture("p4.json")),
        FakeResponse(200, []),
        FakeResponse(200, load_fixture("p4_gas.json")),
    )
    client = make_client(session)
    # Exactly what the coordinator passes in: no gas EAN, no tariffs.
    stored_address = UmeterAddress(account_id="account-1", ean="871687120000000001")
    assert stored_address.gas_ean is None

    snapshot = await client.async_fetch_snapshot(
        stored_address, lookback_days=8, today=date(2026, 9, 2)
    )

    p4_calls = session.calls_to("/api/P4/")
    assert len(p4_calls) == 2
    assert p4_calls[1]["url"].endswith("/871687130000000009/20260826/20260902")
    assert snapshot.gas_total == pytest.approx(3122.65)
    # The live address also carries the tariffs the entry never stored.
    assert snapshot.address.price_peak == pytest.approx(0.26119)
    assert snapshot.address.price_off_peak == pytest.approx(0.20976)


async def test_malformed_gas_payload_does_not_abort_the_electricity_update() -> None:
    """An unusable gas response means 'no gas', never a failed poll."""
    session = FakeSession(
        token_response(),
        FakeResponse(200, load_fixture("customer_gas.json")),
        FakeResponse(200, load_fixture("p4.json")),
        FakeResponse(200, []),
        FakeResponse(200, []),  # gas endpoint answers 200 with an unusable body
    )
    client = make_client(session)
    _, addresses = parse_customer(load_fixture("customer_gas.json"))

    snapshot = await client.async_fetch_snapshot(
        addresses[0], lookback_days=8, today=date(2026, 9, 2)
    )

    assert snapshot.gas_total is None
    assert snapshot.gas_source is None
    assert snapshot.electricity_consumption_total == pytest.approx(10898.55)


async def test_build_snapshot_keeps_now_as_the_fifth_positional_argument() -> None:
    """Existing callers pass ``now`` positionally; that must not change meaning.

    ``gas_p4_payload`` was briefly inserted before ``now``, which would have parsed a
    caller's timestamp as gas data and silently replaced the snapshot time with the
    wall clock. It is now keyword-only and appended last.
    """
    _, addresses = parse_customer(load_fixture("customer.json"))
    stamp = datetime(2026, 9, 2, 10, 0, tzinfo=LOCAL_TZ)

    snapshot = build_snapshot(
        addresses[0], load_fixture("customer.json"), load_fixture("p4.json"), None, stamp
    )

    assert snapshot.fetched_at == stamp
    assert snapshot.gas_total is None

    with pytest.raises(TypeError):
        # Sixth positional argument on purpose: gas_p4_payload is keyword-only, so
        # no existing positional caller can be silently rebound.
        build_snapshot(  # pyright: ignore[reportCallIssue]
            addresses[0],
            load_fixture("customer.json"),
            load_fixture("p4.json"),
            None,
            stamp,
            load_fixture("p4_gas.json"),
        )


async def test_empty_p4_response_is_an_error() -> None:
    session = FakeSession(
        token_response(),
        FakeResponse(200, load_fixture("customer.json")),
        FakeResponse(200, {"beginReadings": {}, "aData": []}),
        FakeResponse(200, []),
    )
    client = make_client(session)
    address = UmeterAddress(account_id="account-1", ean="871687120000000001")

    with pytest.raises(UmeterResponseError):
        await client.async_fetch_snapshot(address)


async def test_failing_metering_point_call_does_not_break_the_poll() -> None:
    session = FakeSession(
        token_response(),
        FakeResponse(200, load_fixture("customer.json")),
        FakeResponse(200, load_fixture("p4.json")),
        FakeResponse(500, {"error": "boom"}),
    )
    client = make_client(session)
    address = UmeterAddress(account_id="account-1", ean="871687120000000001")

    snapshot = await client.async_fetch_snapshot(address)
    assert snapshot.electricity_consumption_total == pytest.approx(10898.55)


# ---------------------------------------------------------------------------
# monotonic persistence
# ---------------------------------------------------------------------------


async def test_monotonic_merge_keeps_the_higher_value() -> None:
    _, addresses = parse_customer(load_fixture("customer.json"))
    snapshot = build_snapshot(addresses[0], load_fixture("customer.json"), load_fixture("p4.json"))

    merged, totals, changed = merge_monotonic(snapshot, {})
    assert changed is True
    assert totals["electricity_consumption_total"] == pytest.approx(10898.55)

    # A corrected (lower) reading must not win over the stored one.
    lower = build_snapshot(
        addresses[0],
        load_fixture("customer.json"),
        {
            "beginReadings": {"r181": 6100.0, "r182": 4700.0},
            "aData": [
                {"usage": {"r181": 0.0, "r182": 0.0}},
            ],
        },
    )
    merged, totals, changed = merge_monotonic(lower, totals)
    assert changed is False
    assert merged.electricity_consumption_total == pytest.approx(10898.55)
    assert merged.electricity_consumption_peak == pytest.approx(4708.5)
