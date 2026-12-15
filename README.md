# Origin Energy for Home Assistant (extended)

This is a fork of [JKook-Plus/ha-origin-energy](https://github.com/JKook-Plus/ha-origin-energy)
(MIT licensed) that adds an option to start Origin's data after manually
entered statistics; see [Adding Origin's data after hand-entered readings](#adding-origins-data-after-hand-entered-readings).
It keeps the same integration domain (`origin_energy`), so it replaces the
original rather than running beside it.

Pulls your electricity usage and cost from Origin Energy into Home
Assistant's **Energy dashboard**, with hourly detail and full history back
to the start of your agreement.

> **Unofficial and independent.** This project is not affiliated with,
> endorsed by, or sponsored by Origin Energy Limited, who provide no
> support for it. "Origin Energy" and the Origin logo are their
> trademarks. The name is used here only to identify the service this
> integration connects to, and this repository contains no Origin logo. See [TRADEMARKS.md](TRADEMARKS.md).

![Australia only](https://img.shields.io/badge/region-Australia-blue)
![Electricity](https://img.shields.io/badge/fuel-electricity-yellow)
![hacs](https://img.shields.io/badge/HACS-custom%20repository-orange)

## What you get

- **Hourly** consumption and cost as long-term statistics, ready to select
  in the Energy dashboard.
- A **historical backfill** on first run, going back to the day your
  agreement started (or two years, whichever is shorter).
- **Data is written once.** Each poll re-reads the last few days to pick up
  late or missing data, but an hour that already has data is never changed,
  even if Origin later restates it.
- One `sensor.origin_energy_last_update` timestamp for automations that
  want to know the import ran.

Origin publishes usage once a day and always a day or so behind, in a
single batch covering the whole previous day. The hour that batch lands
moves around, so this polls **every 4 hours** by default rather than
racing it once a day — change it under **Configure** on the integration
(1–24 hours). It is not, and cannot be, a live power meter — for that you
want a CT clamp or a smart plug.

## Requirements

- An Origin Energy **electricity** account with usage data in My Account.
  Gas is not supported; see [Limitations](#limitations).
- Home Assistant **2025.11 or newer** (it uses `mean_type` and
  `unit_class` on statistics metadata).
- The recorder integration enabled, which it is by default.

## Install

### HACS

1. Install [HACS](https://hacs.xyz/docs/setup/download) if you haven't already.
2. [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=tkargas&repository=ha-origin-energy-extended&category=integration)
3. Press **Download**.
4. Restart Home Assistant.

That button adds this repository to HACS for you. If it doesn't work — the
My Home Assistant links need to be [set up
once](https://my.home-assistant.io/) per instance — do it by hand instead:
**HACS → ⋮ → Custom repositories**, add this repository's URL with category
**Integration**, then install **Origin Energy** and restart.

### Manual

Copy `custom_components/origin_energy` into your `config/custom_components/`
directory and restart Home Assistant.

## Set up

[![Open your Home Assistant instance and start setting up a new integration.](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=origin_energy)

Or by hand: **Settings → Devices & services → Add integration → Origin
Energy.**

It asks for one thing: a session cookie. Origin's login form is behind
Kasada bot protection that refuses any non-browser client, so there is no
username-and-password path — you sign in once in a real browser and hand
over the resulting session.

To get it:

1. Sign in at [originenergy.com.au](https://www.originenergy.com.au)
   **with DevTools closed** — the bot protection fails the login silently
   if the panel is open.
2. In the same tab, go to
   `https://id.originenergy.com.au/.well-known/jwks.json`. It is just
   Auth0's public keys; the point is to land on that domain so its cookies
   become visible.
3. DevTools (<kbd>F12</kbd>) → **Application** (or **Storage** in Firefox)
   → **Cookies** → `https://id.originenergy.com.au`.
4. Copy the full value of the **`auth0`** cookie — click the row and copy
   from the detail pane, since the column truncates it. It starts with
   `s%3A`. Don't grab `auth0_compat`, which sits next to it and looks
   nearly identical.
5. Paste it into Home Assistant.

[docs/session-cookie.md](docs/session-cookie.md) has a fallback method and
more detail on why it works this way.

**You should only need to do this once.** Auth0 pushes the cookie's ~100
day expiry forward every time the integration refreshes, and the new value
is saved back, so a daily poll keeps the session alive indefinitely. If it
ever does lapse, Home Assistant raises a re-authentication prompt and your
history is kept.

## Add it to the Energy dashboard

Nothing appears automatically — you have to point the dashboard at the
statistics once. The first import runs in the background and takes a
minute or two, so if the dropdowns are empty, give it a moment and
reload.

Go to **Settings → Dashboards → Energy → Grid consumption → Add
consumption**, and in the *Configure grid connection* dialog:

| Field | Set it to |
|---|---|
| **Energy imported from grid** | `Origin Energy consumption` |
| **Energy exported to grid** | *leave empty* — solar export isn't imported yet |
| **Cost tracking** | **Use an entity tracking the total costs** |
| **Entity with the total costs** | `Origin Energy cost` |
| **Type of power measurement** | **No power sensor** |

Then **Save**.

Two of those are easy to get wrong. *Use an entity with current price*
looks plausible but is for a live tariff — Origin gives costs already
calculated, so the total-cost option is the right one. And **No power
sensor** is correct rather than a limitation: power sensors measure
instantaneous watts, and this data is hourly totals arriving a day late.
There is nothing live to attach.

Once saved, the dashboard shows your full history straight away rather
than starting from today, because the statistics for those months already
exist.

Statistics are named `origin_energy:<agreement>_energy_consumption` and
`origin_energy:<agreement>_energy_cost`.

### If it isn't in the dropdown

The list only offers statistics that already exist, so an empty dropdown
means the backfill hasn't written anything yet. Check
**Developer tools → Statistics** and filter for `origin_energy` — if
nothing is there, see [Troubleshooting](#troubleshooting).

### Not doubling up days you entered by hand

If you keep a statistic of manually entered readings for the same meter (for
example `sensor.electricity_meter_total`), set it under **Settings → Devices
& services → Origin Energy → Configure → Manual statistic**. Find the exact
id in **Developer tools → Statistics**.

The rule is applied one local day at a time:

- **A day on which that statistic recorded usage** (a non-zero change): nothing
  from Origin is added for that day.
- **Every other day** (before your manual data, after it, or a gap between
  manual days): Origin's data is added as normal.

Your statistic is only ever read, never written. Origin's data for a manual
day may still be downloaded, but it is not added to the statistics.

- A sensor that keeps recording by itself has a row for every hour, but on
  days nobody entered anything those rows carry no change, so those days still
  get Origin's data.
- Add **both** statistics as grid consumption sources in the Energy
  dashboard.
- Origin publishes about a day late, so the newest day appears the day after.
- The check runs on every update. If you add manual data for a day that
  Origin already filled in, that day is counted twice until you tick the
  box below.
- **Already seeing days counted twice?** In the same Configure dialog tick
  **Clear Origin's imported data now…** and submit. That deletes Origin's two
  statistics (never yours) and re-imports everything from Origin except days
  on which your statistic has data. It resets to off afterwards.
- A mistyped id stops the import with an error in the log rather than
  writing over your manual days. Clear the field to go back to importing
  everything.

### Filling days Origin has no data for from United Energy

Origin's feed sometimes misses a day, or stops for a few days. The same
meter's readings are also published by the distributor, United Energy, on
its myEnergy portal (myenergy.ue.com.au). To use it as a fallback, go to
**Settings → Devices & services → Origin Energy → Configure → Sign in to
United Energy**, enter your myEnergy email and password, then the code
myEnergy sends by email or SMS.

The rule is applied one local day (12:00 am to 11:59 pm) at a time, on
every update:

1. **A day with manual data** (see above): nothing is written, from anywhere.
2. **A day that already has data**, from Origin or United Energy: nothing is
   changed, ever. Origin's later corrections are not applied, and if Origin's
   data turns up for a day United Energy filled, it is not imported.
3. Otherwise **Origin is checked first**; if it has the day, its data is used.
4. If Origin has nothing, **United Energy is checked**; once the day is over
   and United Energy has all of it, its data is used.
5. If neither has the day yet, both are checked again on the next update.

United Energy's hours go into Origin's own consumption statistic, so the
Energy dashboard sees one series. United Energy gives no prices, so those
days add nothing to the cost statistic.

- The password is used once and not stored. myEnergy wants a new code on
  every sign-in, so the session is kept alive instead (a request every 45
  minutes). If it ends anyway (for example Home Assistant was off for a few
  hours), a repair notice asks you to sign in again; Origin keeps importing
  on its own meanwhile.
- Signing out stops new days being filled. Days already filled stay as they
  are.
- **When Origin is down** (its site is unreachable, or its session was
  revoked, e.g. by a password change): the integration still loads, so you
  can still sign in to United Energy from Configure, and each update still
  fills days from United Energy by the same rule, as if Origin had nothing
  for them. The update is then reported as failed, so the Origin Energy
  sensors show unavailable until Origin is back. A revoked session also
  raises a "Reauthentication required" prompt for a new `auth0` cookie.
  Days filled while Origin was down keep United Energy's data (rule 2).
- Not yet tested against a live United Energy account: the portal is the
  one CitiPower and Powercor use, and the United Energy username suffix
  (`.UE`) is inferred. If sign-in is refused with the right password, try
  typing your email with the suffix yourself, e.g. `you@example.com.UE`.
- The myEnergy client is adapted from
  [ha-citipower-myenergy](https://github.com/markesss/ha-citipower-myenergy)
  (MIT).

### Auto or Manual import

**Settings → Devices & services → Origin Energy → Configure → Import
settings → Import mode**:

- **Auto** (default): every update imports from Origin, and fills days Origin
  has no data for from United Energy (if signed in), as described above. Data
  already imported is never changed.
- **Manual**: nothing is imported automatically. Three entities become
  available on the Origin Energy device:
  - **Day to import** (`date.origin_energy_day_to_import`): the day to pull
    in. It defaults to yesterday and is remembered across restarts.
  - **Import day from Origin** and **Import day from United Energy**: press
    one to replace that **whole day** with the chosen source's data, even if
    the day already had data. Every later hour keeps its usage; only the
    running totals after the day are recomputed so the Energy dashboard stays
    right.

  A button only replaces the day when the source has all of it; otherwise
  nothing is changed and Home Assistant shows why (not over yet, the source
  doesn't have every hour, not signed in to United Energy). United Energy
  has no prices, so a day taken from it has no cost; taking it from Origin
  brings the cost back.

The buttons ignore the manual statistic: pressing one is an explicit choice.
In Auto mode they are shown as unavailable.

### Seeing a meter total

The integration adds a sensor, **Electricity meter total**
(`sensor.origin_energy_electricity_meter_total`), so you can watch a running
meter reading without typing it in:

> the manual sensor's reading + usage added to the manual statistic by hand
> since that reading + what Origin has reported since the day that reading
> last changed

It is updated on every poll. It only reads the two statistics and has no
state class, so Home Assistant records no statistics for it and the Energy
dashboard cannot use it: nothing is counted twice. Its attributes show the
reading and day it started from, and the kWh added since by hand
(`manual_usage_since`) and by Origin (`origin_usage_since`).

- When the sensor's reading changes (you enter a new reading) it starts again
  from that reading.
- A statistic you add or adjust by hand for a day, without the sensor's value
  changing, does not restart it: that usage is simply added.
- The reading is taken as the end of the day it changed, so usage later that
  same day is not included until the next reading.
- With no manual statistic it is simply the total Origin has reported.

## Limitations

Measured against a live account, not assumed —
[docs/api-reference.md](docs/api-reference.md) has the evidence.

- **Electricity only.** The API exposes gas usage in the same shape, but
  it has never been tested against a real gas account, so it is not
  offered rather than shipped on a guess.
- **A day behind.** Origin's own `lastReadingDate` is typically yesterday.
  Nothing can make this real-time.
- **History starts at your agreement.** Data does not exist before
  `validFrom`; earlier windows come back as empty buckets, not an error.
- **Solar export is not imported.** The API carries feed-in fields and the
  client reads them, but nothing has been verified against an account that
  actually has solar, so they are not written as statistics.
- **One meter per entry.** Accounts with several agreements get the active
  one; add a second entry for another.

## Troubleshooting

**"That session cookie was rejected."** The value is usually truncated —
copy it from the detail pane rather than the Value column. Check it starts
with `s%3A`, and that you took `auth0` rather than `auth0_compat`.

**"Origin's bot protection refused the request."** Different problem: the
request never reached the login server, so your cookie is probably fine.
Wait a few minutes and retry.

**Energy dashboard shows nothing.** The backfill runs in the background
after setup; give it a minute, then check
**Developer tools → Statistics** for `origin_energy:`. The dashboard only
lists statistics that already exist.

**Numbers stop updating.** Check the `sensor.origin_energy_last_update`
timestamp. Enable debug logging to see what the poll is doing:

```yaml
logger:
  logs:
    custom_components.origin_energy: debug
```

## Development

```bash
python3 tools/test_api_unit.py         # agreement selection, retries, request shape
python3 tools/test_statistics_unit.py  # sums, units, de-duplication, DST fold
python3 tools/test_manual_days_unit.py  # manual-day skipping; needs no Home Assistant
```

The first two run offline against a faked session, but import Home Assistant, so
run them wherever HA is installed — inside the container is easiest:

```bash
docker cp custom_components/origin_energy homeassistant:/tmp/origin_energy_test/
docker cp tools/. homeassistant:/tmp/origin_energy_test/
docker exec -i homeassistant python3 /tmp/origin_energy_test/test_api_unit.py
```

`tools/verify_against_csv.py` reconciles the API against a CSV export
downloaded from My Account — the end-to-end check worth running after any
change to the query or import path. See [tools/README.md](tools/README.md).

## How it works

Home Assistant's long-term statistics take hourly buckets carrying an
absolute running sum, which is exactly the shape Origin returns: dated
totals rather than a ticking meter. So the integration writes **external
statistics** directly instead of faking an ever-increasing sensor — the
same approach core's `opower` integration uses for utility billing data.

**The energy data is not an entity.** `origin_energy:…_energy_consumption`
and `…_energy_cost` are statistics, not sensors: they live in the
recorder's `statistics` table, appear under **Developer tools →
Statistics**, and will not show up in **Developer tools → States** or in
templates. The Energy dashboard reads statistics directly, which is why
this works without an entity in between.

The one real entity is `sensor.origin_energy_last_update` — a timestamp of
the last successful import, for automations and troubleshooting. No energy
data flows through it.

Consequences worth knowing:

- Sums must be written in chronological order, so the backfill runs
  oldest-first and re-derives totals from the point before any window it
  re-imports.
- Re-importing is safe. Statistics are keyed by start time, so a
  re-run overwrites rather than duplicating.
- An interrupted backfill starts over rather than leaving a hole.

## Licence

The **code** is MIT — see [LICENSE](LICENSE).

That licence does not extend to Origin Energy's trademarks, which remain
their property. This fork ships no Origin logo; if you add one, the marks
are yours to consider separately — [TRADEMARKS.md](TRADEMARKS.md) sets out
the position.
