# umeter.nl for Home Assistant

Unofficial Home Assistant custom integration that pulls your electricity (and,
when the API exposes it, gas) meter readings from [umeter.nl](https://www.umeter.nl)
into Home Assistant, so the built-in **Energy dashboard** can use them as
long-term statistics.

> **This is unofficial and reverse engineered.** It talks to the private web
> API of the umeter.nl web app (`app.umeter.nl`) with your own account. There is
> no public API documentation and no affiliation with umeter.nl, its supplier
> or the Dutch grid operators. The endpoints, field names and semantics can
> change or disappear at any time and break this integration. Use at your own
> risk, with your own account only.

Tested against: a mocked/replayed API only. **No part of this project has ever
been run against a real umeter.nl account** (see [Limitations](#limitations)).

## What you get

| Entity | Unit | device_class | state_class | Where it comes from |
| --- | --- | --- | --- | --- |
| Electricity consumption | kWh | `energy` | `total_increasing` | `beginReadings.r181 + r182` plus the deltas of all periods |
| Electricity consumption peak | kWh | `energy` | `total_increasing` | `r182` (normaal tarief) |
| Electricity consumption off-peak | kWh | `energy` | `total_increasing` | `r181` (dal tarief) |
| Electricity return | kWh | `energy` | `total_increasing` | `r281 + r282` (back to the grid) |
| Electricity return peak | kWh | `energy` | `total_increasing` | `r282` |
| Electricity return off-peak | kWh | `energy` | `total_increasing` | `r281` |
| Gas consumption | m³ | `gas` | `total_increasing` | only if the API exposes a gas counter (see [Gas](#gas)) |
| Peak tariff | EUR/kWh | – | – | `addresses[].eEan.pricePeak` |
| Off-peak tariff | EUR/kWh | – | – | `addresses[].eEan.priceOffPeak` |

The return entities only exist when the meter actually reports production;
the gas entity only exists when a gas counter is found in the API response.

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
without new data. Requests carry a `homeassistant-umeter/0.1.0` user agent.

## Energy dashboard

*Settings → Dashboards → Energy*:

* **Electricity grid → Grid consumption**: add *Electricity consumption*.
* **Return to grid**: add *Electricity return* (if you have solar panels).
* **Gas consumption**: add *Gas consumption* (if the entity exists).
* Optionally add the tariff entities to a normal card; they are prices, not
  statistics, and are not meant for the Energy dashboard.

Because the data comes from the grid operator, readings typically lag behind by
hours to a day; expect the dashboard to catch up rather than show live power.

## How the API works (reverse engineered)

From the Java project [bertrik/umeter-api](https://github.com/bertrik/umeter-api)
and its recorded fixtures:

* **Auth**: `POST https://auth.umeter.nl/token`, `application/x-www-form-urlencoded`
  with `grant_type=password&username=…&password=…`. Response:
  `access_token`, `expires_in`, `refresh_token`, `token_type`, `scope`,
  `userName`, `accountId`. Everything else uses `Authorization: Bearer <token>`.
  A `400 {"error":"invalid_request"}` is returned for malformed grants.
* **Account**: `GET https://app.umeter.nl/api/customer` → `id` (account UUID),
  `addresses[]` with `street`, `city`, and `eEan{ean, pricePeak, priceOffPeak, flatFee, peakHourEndsOn}`.
  Unauthenticated it answers `401`.
* **Readings**: `GET https://app.umeter.nl/api/P4/{ean}/{from}/{to}?explain=false`
  with `yyyyMMdd` dates. Response: `beginReadings{r181,r182,r281,r282}` +
  `beginReadingsDate`, `aData[]` with `dateFrom`/`dateTo` (`YYYY-MM-DD HH:MM:SS`,
  Europe/Amsterdam), `usage{r181,r182,r281,r282}`, `cost`, `totalCost`,
  optional `temperature`, plus `sunInfo` and (when `explain=true`) a Dutch tariff
  breakdown (`Normaaltarief`, `Daltarief`, `Energiebelasting`, `btw`, …).
  Granularity depends on the span: ≤ 24 h → 15 minutes, 25 h–4 days → hourly,
  ≥ 5 days → daily. This integration asks for 8 days, i.e. one value per day.
* **Day requests**: `GET https://mp.umeter.nl/api/MP/LastDayRequests?eanId={ean}&number={n}`
  returns bookkeeping about the requests umeter.nl sent to the grid operator
  (`requestLast.status`, `responseLast.status`, `queryDate`, …). Called
  opportunistically and only used for gas detection; a failure never fails a poll.

### Counter mapping

DSMR counters, as used by the API:

| Field | DSMR | Meaning |
| --- | --- | --- |
| `r181` | 1.8.1 | electricity consumed, tariff 1 |
| `r182` | 1.8.2 | electricity consumed, tariff 2 |
| `r281` | 2.8.1 | electricity returned, tariff 1 |
| `r282` | 2.8.2 | electricity returned, tariff 2 |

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

* Never executed against a real umeter.nl account — every value in this repo
  comes from replayed fixtures and mocked responses. Field names, the exact
  format of `beginReadingsDate`, and the behaviour for accounts with multiple
  addresses are unverified.
* Only the **first** address with an EAN of an account is used.
* Values lag behind reality: the grid operator delivers the readings, and
  umeter.nl imports them at most a few times per day.
* Gas support is a heuristic and unverified (see above).
* Reauthentication, token expiry (only `expires_in` and one retry on `401`),
  rate limits and server-side changes of the private API are all untested
  against the live service.
* This integration is not in HACS by default; add it as a custom repository.

## License

MIT — see [LICENSE](LICENSE). Not affiliated with umeter.nl.
