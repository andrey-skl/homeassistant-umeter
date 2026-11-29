# umeter.nl for Home Assistant

Unofficial Home Assistant custom integration that pulls your electricity and gas
meter readings from [umeter.nl](https://www.umeter.nl)
into Home Assistant, so the built-in **Energy dashboard** can use them as
long-term statistics.

> **This is unofficial and reverse engineered.** It talks to the private web
> API of the umeter.nl web app (`app.umeter.nl`) with your own account. There is
> no public API documentation and no affiliation with umeter.nl, its supplier
> or the Dutch grid operators. The endpoints, field names and semantics can
> change or disappear at any time and break this integration. Use at your own
> risk, with your own account only.

Tested against: a real Dutch residential account, since **0.2.0**. Electricity
(six counters) and gas read correctly, and the gas metering point was confirmed
on a live account — see [Limitations](#limitations) for what remains unverified.

## What you get

| Entity | Unit | device_class | state_class | Where it comes from |
| --- | --- | --- | --- | --- |
| Electricity consumption | kWh | `energy` | `total_increasing` | `beginReadings.r181 + r182` plus the deltas of all periods |
| Electricity consumption peak | kWh | `energy` | `total_increasing` | `r182` (normaal tarief) |
| Electricity consumption off-peak | kWh | `energy` | `total_increasing` | `r181` (dal tarief) |
| Electricity return | kWh | `energy` | `total_increasing` | `r281 + r282` (back to the grid) |
| Electricity return peak | kWh | `energy` | `total_increasing` | `r282` |
| Electricity return off-peak | kWh | `energy` | `total_increasing` | `r281` |
| Gas consumption | m³ | `gas` | `total_increasing` | the gas metering point: `beginReadings.r180` plus the deltas, polled with the address's gas EAN (see [Gas](#gas)) |
| Peak tariff | EUR/kWh | – | – | `addresses[].eEan.pricePeak` |
| Off-peak tariff | EUR/kWh | – | – | `addresses[].eEan.priceOffPeak` |

The return entities exist when the meter reports the return counters (a reported
`0.0` counts — that is a meter which has not returned anything yet, not a missing
counter). The gas entity is registered whenever the address carries a gas EAN, and
shows `unknown` until readings arrive. The tariff entities only exist for accounts
whose address exposes `pricePeak`/`priceOffPeak`; many do not, including the
account this was verified against.

The meter values are **cumulative readings**, not per-day figures: umeter.nl
returns the absolute reading at the start of a period plus per-period *deltas*,
and the integration adds them up. The result is persisted with Home Assistant's
storage helper and never allowed to move backwards (see
`custom_components/umeter/totals.py`), so `total_increasing` — required for the
Energy dashboard's long-term statistics — stays valid across restarts and small
corrections by the grid operator. Per-day and per-tariff *deltas* are not
published as totals.

## Installation

### HACS (custom repository)

1. HACS → **⋮** → *Custom repositories*.
2. Add `https://github.com/andrey-skl/homeassistant-umeter` with category
   **Integration**.
3. Install "umeter.nl", restart Home Assistant.

### Manual

Copy `custom_components/umeter/` into the `custom_components/` directory of your
Home Assistant configuration and restart Home Assistant.

## Configuration

1. *Settings → Devices & services → Add integration → umeter.nl*.
2. Enter the e-mail address and password you use on `app.umeter.nl`.
   The credentials are validated by logging in before the entry is created.
3. Done. One device per metering point (EAN) is created.

The username and password are stored in the config entry (`.storage/core.config_entries`),
plaintext like every other Home Assistant credential; they are only used at
runtime to obtain a bearer token. If the password changes, Home Assistant asks
you to reauthenticate instead of failing silently.

### Options

*Settings → Devices & services → umeter.nl → Configure* sets the poll interval
(default **60 minutes**, allowed 15–1440). umeter.nl receives new values from the
grid operator roughly once a day, so polling faster mostly costs requests
without new data. Requests carry a `homeassistant-umeter/0.3.0` user agent.

## Energy dashboard

*Settings → Dashboards → Energy*:

* **Electricity grid → Grid consumption**: add *Electricity consumption*.
* **Return to grid**: add *Electricity return* (if you have solar panels).
* **Gas consumption**: add *Gas consumption* (if the entity exists).
* Optionally add the tariff entities to a normal card; they are prices, not
  statistics, and are not meant for the Energy dashboard.

Because the data comes from the grid operator, readings typically lag behind by
hours to a day; expect the dashboard to catch up rather than show live power.

### History before installation

Home Assistant statistics begin when an entity is created, so on a fresh install the
days before it existed stay empty — a sensor cannot fill in its own past.

The API, however, already returns a window of daily periods (~7 days with the 8-day
request this integration makes). Since 0.3.0 the integration imports those periods as
long-term statistics **once, on first setup**, so the dashboard starts with a week of
history instead of a hole. It does this only when a statistic has no rows yet, and
records that it ran, so restarts never rewrite the recorder's own data.

Sub-hourly periods (the API answers with 15-minute rows for short windows) are folded
into their hour, because Home Assistant requires statistics timestamps to be the top
of an hour. Only the window the API exposes can be recovered — anything older is gone.

## How the API works (reverse engineered)

From the Java project [bertrik/umeter-api](https://github.com/bertrik/umeter-api)
and its recorded fixtures:

* **Auth**: `POST https://auth.umeter.nl/token`, `application/x-www-form-urlencoded`
  with `grant_type=password&username=…&password=…`. Response:
  `access_token`, `expires_in`, `refresh_token`, `token_type`, `scope`,
  `userName`, `accountId`. Everything else uses `Authorization: Bearer <token>`.
  A `400 {"error":"invalid_request"}` is returned for malformed grants.
* **Account**: `GET https://app.umeter.nl/api/customer` → `id` (account UUID),
  `addresses[]` with `street`, `city`, and `eEan{ean, pricePeak, priceOffPeak, flatFee, peakHourEndsOn}`
  plus `gEan{ean, status}` when the address has a gas meter — that second EAN is
  what gas readings are polled with. Unauthenticated it answers `401`.
* **Readings**: `GET https://app.umeter.nl/api/P4/{ean}/{from}/{to}?explain=false`
  with `yyyyMMdd` dates. Response: `beginReadings{r181,r182,r281,r282}` +
  `beginReadingsDate`, `aData[]` with `dateFrom`/`dateTo` (`YYYY-MM-DD HH:MM:SS`,
  Europe/Amsterdam), `usage{r181,r182,r281,r282}`, `cost`, `totalCost`,
  optional `temperature`, plus `sunInfo` and (when `explain=true`) a Dutch tariff
  breakdown (`Normaaltarief`, `Daltarief`, `Energiebelasting`, `btw`, …).
  Granularity depends on the span: ≤ 24 h → 15 minutes, 25 h–4 days → hourly,
  ≥ 5 days → daily. This integration asks for 8 days, i.e. one value per day for
  electricity and usually one per day for gas.
  The **same endpoint** serves gas when the gas EAN is passed: the counters become
  `r180`, with `beginReadings`/`endReadings`/`aData[].usage` and hourly periods.
* **Day requests**: `GET https://mp.umeter.nl/api/MP/LastDayRequests?eanId={ean}&number={n}`
  returns bookkeeping about the requests umeter.nl sent to the grid operator
  (`requestLast.status`, `responseLast.status`, `queryDate`, …). Fetched for
  completeness only — it does **not** drive any entity, and a failure never fails
  a poll.

### Counter mapping

DSMR counters, as used by the API:

| Field | DSMR | Meaning |
| --- | --- | --- |
| `r181` | 1.8.1 | electricity consumed, tariff 1 |
| `r182` | 1.8.2 | electricity consumed, tariff 2 |
| `r281` | 2.8.1 | electricity returned, tariff 1 |
| `r282` | 2.8.2 | electricity returned, tariff 2 |
| `r180` | 24.2.1 | gas consumed, m³ — gas metering point, hourly periods |

Which of tariff 1/2 is peak is a property of the meter, not of the protocol.
In the reference fixture (`p4data.json`) `r182` is the counter that moves
between 07:00 and 23:00, and the tariff breakdown of the same response lists
its total (4.33 kWh) as **Normaaltarief** while `r181` (2.72 kWh) is
**Daltarief**. This integration therefore labels `r182` as *peak* and `r181` as
*off-peak*. Some DSMR documentation numbers 1.8.1 as "tariff 1 / normaal"; if
your meter turns out to be the other way round, the two entities are simply
swapped — the sum (Electricity consumption) and the return entities are
unaffected.

## Gas

Gas **is** available, but it is a **separate metering point**, not a field on the
electricity payload. The address object carries a gas EAN next to the electricity
EAN:

```json
{ "eEan": { "ean": "871687120000000001", ... },
  "gEan": { "ean": "871687130000000009", ... } }
```

Polling the **same** `GET /api/P4/{ean}/{from}/{to}` endpoint with the *gas* EAN
returns the gas series, with the counter `r180` instead of `r181/r182/r281/r282`:

```json
{ "beginReadings": { "r180": 3120.75 }, "beginReadingsDate": "20260901",
  "endReadings":   { "r180": 3128.15 },
  "aData": [ { "dateFrom": "...", "dateTo": "...", "usage": { "r180": 0.61 } } ] }
```

So a *Gas consumption* entity is created when, and only when, your address has a
gas EAN. The cumulative reading is `beginReadings.r180` plus the summed
`aData[].usage.r180` deltas, exposed in m³ with `state_class: total_increasing`,
which the Energy dashboard accepts as a gas source.

This was verified against the portal itself (`my.umeter.nl`): the bundle builds
`[baseUrl, "api/P4/", gasEan, "/", from, "/", to]` and the gas view renders
`beginReadings.r180` / `usage.r180` under a “CONSUMPTION (m3)” header. Gas periods
are hourly rather than the electricity 15-minute ones, so an 8-day window usually
comes back as daily gas rows.

Note that the Java reference implementation (`bertrik/umeter-api`) models no gas
at all — it is simply incomplete, which is why gas was long assumed absent.

**If no gas entity appears** and you do see gas usage on umeter.nl, the gas EAN is
missing from your address in the portal (Address → *Gas EAN*). Fix it there and
reload the integration; no code change is involved.

Confirmed on a live account since 0.2.0: the *Gas consumption* entity reports a
real cumulative m³ reading whose diagnostics source is `p4:r180`, next to six
unchanged electricity counters. Worth checking the entity's value against what the
umeter.nl dashboard shows before you build anything on it.

## Tests

```bash
python -m pytest -q
```

The suite needs `pytest-homeassistant-custom-component` (see
`requirements_test.txt`); it exercises the real config flow, reauth flow,
options flow, coordinator, storage and sensor platform in a Home Assistant test
instance. All HTTP is served by in-memory fakes and the test plugin blocks
sockets, so **no network access and no credentials** are involved.

`tests/test_client.py` only needs `aiohttp` + `pytest` and can be run without
Home Assistant (`python -m pytest tests/test_client.py`).

## Limitations

* Verified on one real Dutch residential account (electricity, gas). Accounts with
  **multiple** addresses, multiple meters per address, a gas meter but no
  electricity meter, or a non-residential connection are untested.
* Only the **first** address with an EAN of an account is used.
* Values lag behind reality: the grid operator delivers the readings, and
  umeter.nl imports them at most a few times per day.
* Gas is hourly at finest, so the 8-day window this integration requests comes
  back as daily rows. It needs a gas EAN on the address: if you see gas on
  umeter.nl but no gas entity appears, the gas EAN is missing from the address in
  the portal (Address → *Gas EAN*) — reload after adding it.
* Adding a gas EAN in the portal requires reloading the integration before the
  entity appears; entities are only created at setup.
* The tariff entities need `pricePeak`/`priceOffPeak` on the address, which the
  verified account does not expose at all.
* Reauthentication, token expiry (only `expires_in` and one retry on `401`),
  rate limits and server-side changes of the private API are all untested
  against the live service.
* This integration is not in HACS by default; add it as a custom repository.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with umeter.nl.
