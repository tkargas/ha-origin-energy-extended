#!/usr/bin/env python3
"""
Offline checks for skipping days that already have manual data.

Runs without Home Assistant installed: the HA/aiohttp modules are stubbed
and the recorder is replaced by an in-memory statistics table, so the real
coordinator code (_async_backfill, _async_import_recent, _build_statistics)
runs against a fake Origin API and a fake store. When Home Assistant *is*
importable the stubs are skipped for the parts that need no recorder.

Usage:
    python tools/test_manual_days_unit.py
"""
import asyncio
import sys
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).parent.parent / "custom_components"))

FAILURES = 0


def check(label, got, want) -> None:
    global FAILURES
    if got == want:
        print(f"  ok   {label}")
    else:
        FAILURES += 1
        print(f"  FAIL {label}\n         got  {got!r}\n         want {want!r}")


UTC = timezone.utc


def hr(day, hour, month=10):
    return datetime(2026, month, day, hour, tzinfo=UTC)


# --------------------------------------------------------------------------
# Stubs for everything the coordinator imports
# --------------------------------------------------------------------------


def _stub(name, **attrs):
    mod = types.ModuleType(name)
    mod.__dict__["__getattr__"] = lambda attr: MagicMock(name=f"{name}.{attr}")
    mod.__dict__.update(attrs)
    sys.modules[name] = mod
    return mod


class UpdateFailed(Exception):
    pass


class ConfigEntryAuthFailed(Exception):
    pass


class HomeAssistantError(Exception):
    pass


class _DataUpdateCoordinator:
    def __class_getitem__(cls, item):
        return cls


class _FakeDt:
    """Just the bits of homeassistant.util.dt the coordinator uses."""

    NOW = datetime(2026, 10, 30, 10, 0, tzinfo=UTC)

    @staticmethod
    def utcnow():
        return _FakeDt.NOW

    @staticmethod
    def now(tz=None):
        return _FakeDt.NOW.astimezone(tz) if tz else _FakeDt.NOW

    @staticmethod
    def utc_from_timestamp(ts):
        return datetime.fromtimestamp(ts, tz=UTC)

    @staticmethod
    def parse_datetime(text):
        return datetime.fromisoformat(text)


def install_stubs():
    for name in ("aiohttp", "yarl"):
        _stub(name, ClientError=type("ClientError", (Exception,), {}), ClientSession=object, URL=lambda *a, **k: MagicMock())
    ha = _stub("homeassistant")
    _stub("homeassistant.components")
    _stub("homeassistant.components.recorder")
    _stub(
        "homeassistant.components.recorder.models",
        StatisticData=lambda **kw: kw,
        StatisticMetaData=lambda **kw: kw,
    )
    _stub("homeassistant.components.recorder.statistics")
    _stub("homeassistant.config_entries", ConfigEntry=_DataUpdateCoordinator)
    _stub("homeassistant.const")
    _stub("homeassistant.core")
    _stub("homeassistant.exceptions", ConfigEntryAuthFailed=ConfigEntryAuthFailed, HomeAssistantError=HomeAssistantError)
    _stub("homeassistant.helpers")
    _stub("homeassistant.helpers.aiohttp_client")
    # Only imported for the United Energy link, which these tests replace.
    for name in ("event", "storage", "issue_registry"):
        _stub(f"homeassistant.helpers.{name}")
    _stub("certifi")
    _stub(
        "homeassistant.helpers.update_coordinator",
        DataUpdateCoordinator=_DataUpdateCoordinator,
        UpdateFailed=UpdateFailed,
    )
    util = _stub("homeassistant.util")
    util.dt = _FakeDt
    _stub("homeassistant.util.dt", **{k: getattr(_FakeDt, k) for k in ("utcnow", "now", "utc_from_timestamp", "parse_datetime")})
    _stub("homeassistant.util.unit_conversion")
    ha.util = util


try:
    import homeassistant  # noqa: F401
    REAL_HA = True
except ImportError:
    REAL_HA = False

# The coordinator needs the stubs even when HA is present (it talks to a
# recorder), so they are installed unconditionally for this test.
for key in [k for k in sys.modules if k == "homeassistant" or k.startswith("homeassistant.")]:
    del sys.modules[key]
install_stubs()

from origin_energy import coordinator as coord  # noqa: E402
from origin_energy.api import UsageWindow  # noqa: E402
from origin_energy.coordinator import OriginEnergyCoordinator, _ImportCursor  # noqa: E402
from origin_energy.manual_days import (  # noqa: E402
    configured_statistic_id,
    days_with_manual_data,
    end_of_local_day,
    expand_to_local_days,
    last_reading_change,
    local_day,
    parse_statistic_id,
)

# --------------------------------------------------------------------------
# 1. The pure helpers
# --------------------------------------------------------------------------
print("manual_days helpers")
check("blank -> None", parse_statistic_id("   "), None)
check("None -> None", parse_statistic_id(None), None)
check("entity id accepted + lower-cased", parse_statistic_id(" Sensor.Electricity_Meter_Total "), "sensor.electricity_meter_total")
check("external id accepted", parse_statistic_id("origin_energy:123_energy_consumption"), "origin_energy:123_energy_consumption")
for bad in ("sensor", "sensor.", "a.b.c", "has space.x", "sensor.x-y"):
    try:
        parse_statistic_id(bad)
        check(f"malformed {bad!r} rejected", "accepted", "ValueError")
    except ValueError:
        check(f"malformed {bad!r} rejected", "ValueError", "ValueError")
check("stored garbage ignored, not raised", configured_statistic_id({"manual_statistic_id": "nope"}, "manual_statistic_id"), None)
check("stored id read", configured_statistic_id({"manual_statistic_id": "sensor.m"}, "manual_statistic_id"), "sensor.m")


def row(moment, change):
    return {"start": moment.timestamp(), "change": change}


from datetime import date  # noqa: E402

check("a change marks its day", days_with_manual_data([row(hr(22, 12), 5.0)], UTC), frozenset({date(2026, 10, 22)}))
check("zero change does not (a live sensor ticking over)", days_with_manual_data([row(hr(22, h), 0.0) for h in range(24)], UTC), frozenset())
check("rounding noise does not", days_with_manual_data([row(hr(22, 3), 1e-9)], UTC), frozenset())
check("a negative change does", days_with_manual_data([row(hr(22, 3), -2.0)], UTC), frozenset({date(2026, 10, 22)}))
check("a missing change is ignored", days_with_manual_data([{"start": hr(22, 3).timestamp(), "change": None}], UTC), frozenset())
check("None rows", days_with_manual_data(None, UTC), frozenset())
check("two entries on two days", days_with_manual_data([row(hr(22, 1), 1), row(hr(23, 9), 1), row(hr(23, 10), 1)], UTC), frozenset({date(2026, 10, 22), date(2026, 10, 23)}))
check("local_day in UTC", local_day(hr(22, 23), UTC), date(2026, 10, 22))
check("expand_to_local_days (UTC) covers whole days", expand_to_local_days(hr(22, 5), hr(24, 7), UTC), (hr(22, 0), hr(25, 0)))
try:
    sydney = ZoneInfo("Australia/Sydney")
    # 13:30Z on the 30th is 00:30 on the 31st in Sydney (AEDT, +11)
    check("Sydney: an entry at 13:30Z belongs to the NEXT local day", days_with_manual_data([row(hr(30, 13) + timedelta(minutes=30), 3.0)], sydney), frozenset({date(2026, 10, 31)}))
    check("Sydney: an entry at 12:30Z belongs to the same local day", days_with_manual_data([row(hr(30, 12) + timedelta(minutes=30), 3.0)], sydney), frozenset({date(2026, 10, 30)}))
    check("expand_to_local_days (Sydney) widens to local midnights", expand_to_local_days(hr(30, 20), hr(31, 2), sydney), (hr(30, 13), hr(31, 13)))
except Exception as err:  # no tz database on this machine
    print(f"  skip Sydney checks ({err.__class__.__name__}: install tzdata to run them)")

def mrow(moment, state, total):
    return {"start": moment.timestamp(), "state": state, "sum": total}


# a reading entered on the 22nd (100 -> 105), held afterwards
held = [mrow(hr(21, 12), 100.0, 0.0), mrow(hr(22, 12), 105.0, 5.0), mrow(hr(23, 12), 105.0, 5.0), mrow(hr(24, 12), 105.0, 5.0)]
got = last_reading_change(held, UTC)
check("last_reading_change: day + reading + nothing extra", (got.day, got.state, got.sum_after), (date(2026, 10, 22), 105.0, 0.0))
got = last_reading_change(held[:3] + [mrow(hr(25, 9), 112.0, 12.0), mrow(hr(26, 0), 112.0, 12.0)], UTC)
check("last_reading_change: the later reading wins", (got.day, got.state, got.sum_after), (date(2026, 10, 25), 112.0, 0.0))
# usage added to the statistic by hand on the 24th: the sum grows, the sensor does not
edited = held[:3] + [mrow(hr(24, 12), 105.0, 25.0), mrow(hr(25, 12), 105.0, 25.0)]
got = last_reading_change(edited, UTC)
check("last_reading_change: a sum-only edit is not a new reading", (got.day, got.state), (date(2026, 10, 22), 105.0))
check("last_reading_change: ...but its usage is carried", got.sum_after, 20.0)
# a one-hour blip on the 24th that comes back the same day
blip = held[:3] + [mrow(hr(24, 6), 999.0, 5.0), mrow(hr(24, 12), 105.0, 5.0)]
check("last_reading_change: a blip that returns the same day is ignored", last_reading_change(blip, UTC).day, date(2026, 10, 22))
check("last_reading_change: reading never moved", last_reading_change([mrow(hr(22, 12), 100.0, 0.0), mrow(hr(23, 12), 100.0, 0.0)], UTC), None)
check("last_reading_change: single day", last_reading_change([mrow(hr(22, 12), 100.0, 0.0)], UTC), None)
check("last_reading_change: no rows", last_reading_change(None, UTC), None)
check("last_reading_change: rows without a state are ignored", last_reading_change([{"start": hr(22, 1).timestamp(), "state": None, "sum": 1.0}], UTC), None)
check("end_of_local_day (UTC)", end_of_local_day(date(2026, 10, 22), UTC), hr(23, 0))
try:
    check("end_of_local_day (Sydney, AEDT)", end_of_local_day(date(2026, 10, 31), ZoneInfo("Australia/Sydney")), hr(31, 13))
except Exception as err:  # no tz database on this machine
    print(f"  skip ({err.__class__.__name__}: install tzdata to run this)")

# --------------------------------------------------------------------------
# 2. The coordinator against a fake store and a fake Origin
# --------------------------------------------------------------------------
OWN = "origin_energy:111_energy_consumption"
OWN_COST = "origin_energy:111_energy_cost"
MANUAL = "sensor.electricity_meter_total"


class Store:
    """In-memory stand-in for the recorder's hourly statistics."""

    def __init__(self):
        self.rows = {}  # statistic_id -> {start: {"state":..,"sum":..}}
        self.writes = []  # (statistic_id, start) in order
        self.cleared = []

    def put(self, statistic_id, start, state, total, reading=None):
        self.rows.setdefault(statistic_id, {})[start] = {
            "state": state,
            "sum": total,
            "reading": reading,
        }

    def snapshot(self, statistic_id):
        return {s: dict(r) for s, r in self.rows.get(statistic_id, {}).items()}

    # -- the functions the coordinator calls
    def get_last_statistics(self, hass, n, statistic_id, convert, types_):
        rows = self.rows.get(statistic_id)
        if not rows:
            return {}
        start = max(rows)
        return {statistic_id: [{"start": start.timestamp(), "sum": rows[start]["sum"]}]}

    def statistics_during_period(self, hass, start, end, ids, period, units, types_):
        out = {}
        for sid in ids:
            ordered = sorted(self.rows.get(sid, {}).items())
            got = []
            for i, (s, r) in enumerate(ordered):
                assert start is not None, "HA's statistics_during_period needs a real start_time"
                if s < start or (end is not None and s >= end):
                    continue
                entry = {"start": s.timestamp(), "sum": r["sum"]}
                if types_ and "state" in types_:
                    # the manual sensor's reading; Origin's own rows keep what was written
                    entry["state"] = r["reading"] if r["reading"] is not None else r["state"]
                if types_ and "change" in types_:
                    # like HA: relative to the row before it (the first row ever is its own state)
                    entry["change"] = r["sum"] - ordered[i - 1][1]["sum"] if i else r["state"]
                got.append(entry)
            if got:
                out[sid] = got
        return out

    async def block_till_done(self):
        self.blocked = getattr(self, "blocked", 0) + 1

    def clear(self, statistic_ids):
        self.cleared = list(statistic_ids)
        for sid in statistic_ids:
            self.rows.pop(sid, None)

    def add_external(self, hass, metadata, stats):
        for row_ in stats:
            self.put(metadata["statistic_id"], row_["start"], row_["state"], row_["sum"])
            self.writes.append((metadata["statistic_id"], row_["start"]))


class FakeOrigin:
    """Hourly data published up to last_published_hour."""

    def __init__(self, first, last_published_hour):
        self.first = first
        self.last = last_published_hour  # last hour that has data
        self.queries = []
        self.missing_days = set()  # days of the month Origin has no data for
        self.wh = lambda hour: (int(hour.timestamp() // 3600) % 7 + 1) * 100  # 100..700 Wh

    async def async_get_usage(self, agreement, start, end, unit):
        self.queries.append((start, end))
        points = []
        h = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        while h <= end and len(points) < 24 * 8:
            has = self.first <= h <= self.last and h.day not in self.missing_days
            points.append(
                {
                    "type": "ACTUAL" if has else "MISSING",
                    "startDate": h.isoformat(timespec="milliseconds"),
                    "totalConsumedEnergy": self.wh(h) if has else None,
                    "totalCost": 30 if has else None,
                }
            )
            h += timedelta(hours=1)
        return UsageWindow(
            points=points,
            last_reading_date=self.last + timedelta(hours=1),
            consumption_unit="WATT_HOUR",
            cost_unit="CENT",
            has_feed_in=False,
            has_missing_points=False,
        )


async def _run_job(fn, *args):
    return fn(*args)


def make(store, origin, manual_id=None, tz=UTC, united_energy=None):
    ns = types.SimpleNamespace(
        get_instance=lambda hass: types.SimpleNamespace(
            async_add_executor_job=_run_job,
            async_clear_statistics=store.clear,
            async_block_till_done=store.block_till_done,
        ),
        get_last_statistics=store.get_last_statistics,
        statistics_during_period=store.statistics_during_period,
        async_add_external_statistics=store.add_external,
    )
    for name, value in vars(ns).items():
        setattr(coord, name, value)

    c = object.__new__(OriginEnergyCoordinator)
    c.hass = MagicMock()
    c.config_entry = MagicMock()
    c.config_entry.data = {}
    c.config_entry.options = {"manual_statistic_id": manual_id} if manual_id else {}
    c.agreement_id = "111"
    c.timezone = tz
    c.time_unit = "HOURLY"
    c.consumption_statistic_id = OWN
    c.cost_statistic_id = OWN_COST
    c._manual_statistic_id = manual_id
    c._backfill_task = None
    c.united_energy = united_energy
    c.manual_mode = False
    c._import_lock = asyncio.Lock()
    c.backfill_started = 0
    c.async_request_refresh = lambda: None

    async def _api():
        return origin

    async def _history_start():
        return origin.first

    c._async_api = _api
    c._async_history_start = _history_start
    c._start_backfill = lambda: setattr(c, "backfill_started", c.backfill_started + 1)
    return c


def manual_series(store, first, last, entries=None, base=1000.0):
    """A live sensor: a row every hour from first..last. `entries` maps an hour
    to the kWh entered then; every other hour changes by zero."""
    entries = entries or {}
    h, total = first, base
    while h <= last:
        amount = entries.get(h, 0.0)
        total += amount
        store.put(MANUAL, h, amount, total, reading=total)
        h += timedelta(hours=1)


def hours(first, last):
    out, h = [], first
    while h <= last:
        out.append(h)
        h += timedelta(hours=1)
    return out


def day_hours(*days):
    return [h for d in days for h in hours(hr(d, 0), hr(d, 23))]


def run(coro):
    return asyncio.run(coro)


def chained(rows, hours_list, origin_wh):
    """Every listed hour's sum rose by exactly that hour's own value over the row before it."""
    ordered = sorted(rows)
    ok = True
    for h in hours_list:
        i = ordered.index(h)
        if i == 0:
            continue
        ok &= abs(rows[h]["sum"] - rows[ordered[i - 1]]["sum"] - origin_wh(h) / 1000) < 1e-9
    return ok


# ---- A: entries on three days; everything else imports ----------------------
print("A. days with a manual entry are skipped, every other day is added")
store = Store()
manual_series(store, hr(20, 0), hr(30, 9), {hr(22, 12): 21.5, hr(23, 9): 18.0, hr(27, 20): 25.0})
before = store.snapshot(MANUAL)
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
own = store.snapshot(OWN)
check("exactly the days without a manual entry", sorted(own), day_hours(20, 21, 24, 25, 26, 28, 29))
check("manual rows untouched", store.snapshot(MANUAL), before)
check("no write ever targeted the manual statistic", [w for w in store.writes if w[0] == MANUAL], [])
check("sums only count hours that were written", chained(own, sorted(own)[1:], origin.wh), True)
check("backfill marked complete", c.hass.config_entries.async_update_entry.called, True)

# ---- B: a live sensor with no entries blocks nothing -------------------------
print("B. a live sensor with no entries does not block Origin's days")
store = Store()
manual_series(store, hr(20, 0), hr(30, 9))  # every hour, zero change
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
check("all days imported", sorted(store.snapshot(OWN)), day_hours(20, 21, 22, 23, 24, 25, 26, 27, 28, 29))

# ---- C: later polls --------------------------------------------------------
print("C. the next poll adds new days and does not touch skipped ones")
store = Store()
manual_series(store, hr(20, 0), hr(30, 9), {hr(22, 12): 21.5, hr(27, 20): 25.0})
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
origin.last = hr(30, 5)
store.writes.clear()
run(c._async_import_recent())
own = store.snapshot(OWN)
check("the new hours of day 30 were added", [h for h in own if h >= hr(30, 0)], hours(hr(30, 0), hr(30, 5)))
check("nothing was written for the skipped days", [w for w in store.writes if w[1].day in (22, 27)], [])
check("sums stay continuous", chained(own, [h for h in sorted(own)[1:]], origin.wh), True)

# ---- D: the series already has rows on a day that now has a manual entry -------
print("D. option set after Origin's series already existed")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c0 = make(store, origin, None)
run(c0._async_backfill())
old = store.snapshot(OWN)
manual_series(store, hr(20, 0), hr(30, 9), {hr(27, 12): 25.0})
origin.wh = lambda h: (int(h.timestamp() // 3600) % 5 + 1) * 100  # Origin revised every value
store.writes.clear()
c = make(store, origin, MANUAL)
run(c._async_import_recent())
new = store.snapshot(OWN)
check("the skipped day's rows are exactly as they were", {h: r for h, r in new.items() if h.day == 27}, {h: r for h, r in old.items() if h.day == 27})
check("nothing was written for the skipped day", [w for w in store.writes if w[1].day == 27], [])
check("days that already had data are not rewritten with Origin's revisions", new, old)
check("nothing written at all", store.writes, [])

# ---- E: everything covered by manual data ----------------------------------
print("E. every day already has manual data")
store = Store()
manual_series(store, hr(20, 0), hr(30, 9), {hr(d, 12): 20.0 for d in range(20, 31)})
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
check("nothing written", store.snapshot(OWN), {})
run(c._async_import_recent())
check("a later poll writes nothing either", store.snapshot(OWN), {})
check("and does not re-run the whole backfill every poll", c.backfill_started, 0)

# ---- F: mistyped id -------------------------------------------------------------
print("F. manual statistic id with no data")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, "sensor.typo")
try:
    run(c._async_import_recent())
    check("raises UpdateFailed", "no error", "UpdateFailed")
except UpdateFailed as err:
    check("raises UpdateFailed naming the id", "sensor.typo" in str(err), True)
check("nothing was written", store.writes, [])

# ---- G: no option: unchanged behaviour --------------------------------------------
print("G. without a manual statistic everything imports; hours already written are left alone")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, None)
run(c._async_backfill())
check("all days", sorted(store.snapshot(OWN)), day_hours(20, 21, 22, 23, 24, 25, 26, 27, 28, 29))
store.writes.clear()
run(c._async_import_recent())
check("re-reading the overlap writes nothing that already exists", store.writes, [])
origin.last = hr(30, 5)
run(c._async_import_recent())
check("only the new hours are written", sorted(w[1] for w in store.writes if w[0] == OWN), hours(hr(30, 0), hr(30, 5)))

# ---- H: the one-time clear -----------------------------------------------------------
print("H. clear Origin's statistics, then re-import skipping manual days")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c0 = make(store, origin, None)
run(c0._async_backfill())
manual_series(store, hr(20, 0), hr(30, 9), {hr(22, 12): 21.5, hr(23, 9): 18.0})
manual_before = store.snapshot(MANUAL)
check("setup: Origin's series covers the manual days", hr(22, 5) in store.snapshot(OWN), True)
c = make(store, origin, None)
c.config_entry.data = {"backfill_complete": True}
c.config_entry.options = {"manual_statistic_id": MANUAL}
run(c.async_reset_for_manual_statistic())
check("only Origin's own two statistics were cleared", sorted(store.cleared), sorted([OWN, OWN_COST]))
check("Origin's series is empty", store.snapshot(OWN), {})
check("manual untouched", store.snapshot(MANUAL), manual_before)
check("backfill flag turned off", c.hass.config_entries.async_update_entry.call_args.kwargs["data"]["backfill_complete"], False)
run(c._async_backfill())
check("re-import skips exactly the manual days", sorted(store.snapshot(OWN)), day_hours(20, 21, 24, 25, 26, 27, 28, 29))
for bad_id, why in ((OWN, "Origin's own id"), (None, "no id")):
    try:
        bad = make(Store(), origin, None)
        bad.config_entry.options = {"manual_statistic_id": bad_id} if bad_id else {}
        run(bad.async_reset_for_manual_statistic())
        check(f"reset refused with {why}", "accepted", "ValueError")
    except ValueError:
        check(f"reset refused with {why}", "ValueError", "ValueError")

# ---- I: local days in a non-UTC zone ---------------------------------------------------
print("I. 'a day' is the local day")
try:
    sydney = ZoneInfo("Australia/Sydney")
    store = Store()
    # local day 31 Oct (AEDT +11) = 13:00Z on the 30th to 12:00Z on the 31st
    manual_series(store, hr(28, 0), hr(31, 20), {hr(30, 20): 22.0})  # 20:00Z = 07:00 on the 31st, local
    origin = FakeOrigin(hr(28, 0), hr(31, 20))
    _FakeDt.NOW = datetime(2026, 11, 1, 10, 0, tzinfo=UTC)
    c = make(store, origin, MANUAL, tz=sydney)
    run(c._async_backfill())
    own = store.snapshot(OWN)
    local_days_written = {h.astimezone(sydney).date() for h in own}
    check("the local day with the entry is skipped", date(2026, 10, 31) in local_days_written, False)
    check("neighbouring local days are imported", {date(2026, 10, 29), date(2026, 10, 30)} <= local_days_written, True)
    _FakeDt.NOW = datetime(2026, 10, 30, 10, 0, tzinfo=UTC)
except Exception as err:  # no tz database on this machine
    print(f"  skip ({err.__class__.__name__}: install tzdata to run this)")

# ---- J: option change is noticed -------------------------------------------------------
print("J. adopting a changed option")
c = make(Store(), FakeOrigin(hr(20, 0), hr(29, 23)), None)
check("no change -> False", c.async_adopt_manual_statistic(), False)
c.config_entry.options = {"manual_statistic_id": "sensor.electricity_meter_total"}
check("set -> True", c.async_adopt_manual_statistic(), True)
check("then stable -> False", c.async_adopt_manual_statistic(), False)
c.config_entry.options = {}
check("cleared -> True", c.async_adopt_manual_statistic(), True)

# ---- K: the meter total ------------------------------------------------------------
print("K. meter total = last manual reading + Origin's usage after the last manual day")
store = Store()
# entries on the 22nd (reading 1021.5) and 27th (reading 1046.5); sensor holds 1046.5 after
manual_series(store, hr(20, 0), hr(30, 9), {hr(22, 12): 21.5, hr(27, 20): 25.0})
manual_before = store.snapshot(MANUAL)
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
own_before = store.snapshot(OWN)
mt = run(c._async_meter_total())
after_27 = sum(origin.wh(h) / 1000 for h in day_hours(28, 29))
check("reading is the sensor's latest state", mt.reading, 1046.5)
check("reading day is the last day with an entry", mt.reading_day, date(2026, 10, 27))
check("origin kWh counts only the days after it", abs(mt.origin_kwh - after_27) < 1e-9, True)
check("total = reading + origin kWh", abs(mt.total - (1046.5 + after_27)) < 1e-9, True)
check("recorder was drained before reading", getattr(store, "blocked", 0) >= 1, True)
check("nothing was written", store.snapshot(OWN) == own_before and store.snapshot(MANUAL) == manual_before, True)

# a new day of Origin data moves the total by exactly that day
origin.last = hr(30, 5)
run(c._async_import_recent())
mt2 = run(c._async_meter_total())
check("total rises by the new hours", abs((mt2.total - mt.total) - sum(origin.wh(h) / 1000 for h in hours(hr(30, 0), hr(30, 5)))) < 1e-9, True)

# a newer manual entry rebases the total onto it
manual_series(store, hr(20, 0), hr(30, 9), {hr(22, 12): 21.5, hr(27, 20): 25.0, hr(29, 18): 6.0})
mt3 = run(c._async_meter_total())
check("new entry: reading rebased", mt3.reading, 1052.5)
check("new entry: reading day moves", mt3.reading_day, date(2026, 10, 29))
check("new entry: only Origin's usage after that day is added", abs(mt3.origin_kwh - sum(origin.wh(h) / 1000 for h in hours(hr(30, 0), hr(30, 5)))) < 1e-9, True)

# the case that went wrong: usage added to the manual statistic by hand for a day (the
# sum grows from then on, the sensor's own value does not)
EXTRA = 11.0
store = Store()
manual_series(store, hr(20, 0), hr(30, 9), {hr(22, 12): 21.5, hr(27, 20): 25.0})
for h, r in store.rows[MANUAL].items():
    if h >= hr(28, 6):
        r["sum"] += EXTRA  # state is left alone
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
mt = run(c._async_meter_total())
check("hand-added statistic: reading day stays the last real reading", mt.reading_day, date(2026, 10, 27))
check("hand-added statistic: reading stays the sensor's", mt.reading, 1046.5)
check("hand-added statistic: its usage is added to the total", abs(mt.manual_kwh - EXTRA) < 1e-9, True)
check("hand-added statistic: that day is skipped for Origin", hr(28, 12) not in store.snapshot(OWN), True)
check(
    "hand-added statistic: total = reading + hand-added usage + Origin's other days",
    abs(mt.total - (1046.5 + EXTRA + sum(origin.wh(h) / 1000 for h in day_hours(29)))) < 1e-9,
    True,
)

# no manual statistic: just what Origin reported
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, None)
run(c._async_backfill())
mt = run(c._async_meter_total())
check("no manual statistic: total is Origin's whole sum", abs(mt.total - sum(origin.wh(h) / 1000 for h in day_hours(20, 21, 22, 23, 24, 25, 26, 27, 28, 29))) < 1e-9, True)
check("no manual statistic: no reading", (mt.reading, mt.reading_day), (None, None))

# manual stat that never changed: same as none
store = Store()
manual_series(store, hr(20, 0), hr(30, 9))
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
mt = run(c._async_meter_total())
check("manual statistic never changed: total is Origin's whole sum", mt.reading is None and abs(mt.total - mt.origin_kwh) < 1e-9, True)

# Origin has nothing yet
c = make(Store(), FakeOrigin(hr(20, 0), hr(29, 23)), None)
check("no Origin statistics: no total", run(c._async_meter_total()), None)

# manual days that run unbroken from before Origin's first row to the last entry
store = Store()
manual_series(store, hr(20, 0), hr(30, 9), {hr(d, 12): 20.0 for d in range(20, 26)})
origin = FakeOrigin(hr(20, 0), hr(29, 23))
c = make(store, origin, MANUAL)
run(c._async_backfill())
mt = run(c._async_meter_total())
check("entries every day up to the 25th: Origin counts from the 26th", abs(mt.origin_kwh - sum(origin.wh(h) / 1000 for h in day_hours(26, 27, 28, 29))) < 1e-9, True)

# --------------------------------------------------------------------------
# 3. United Energy fills the days Origin has no data for
# --------------------------------------------------------------------------
from origin_energy.ue_fill import day_complete, import_hours, market_days  # noqa: E402
from origin_energy.united_energy.const import MARKET_TZ  # noqa: E402
from origin_energy.united_energy.nem12 import parse_nem12  # noqa: E402

UE_KWH = 0.25  # every United Energy hour, so its rows are easy to tell apart


class FakeLink:
    """Stands in for UnitedEnergyLink: hands back UE_KWH for every hour asked for."""

    def __init__(self, usable=True, has_days=None):
        self.usable = usable
        self.asked = []
        self.has_days = has_days  # None = United Energy has every day

    async def async_fetch_day(self, day, tz):
        got = await self.async_hours_for_days([day], tz)
        return got.get(day)

    async def async_hours_for_days(self, days, tz):
        self.asked.append(sorted(days))
        out = {}
        for d in days:
            if self.has_days is not None and d.day not in self.has_days:
                continue
            start = datetime.combine(d, datetime.min.time(), tzinfo=tz).astimezone(UTC)
            out[d] = [(start + timedelta(hours=i), UE_KWH) for i in range(24)]
        return out


def continuous(rows):
    """Every row's sum is the row before's plus its own state (nothing double counted or lost)."""
    ordered = sorted(rows)
    return all(
        abs(rows[b]["sum"] - rows[a]["sum"] - rows[b]["state"]) < 1e-9
        for a, b in zip(ordered, ordered[1:])
    )


print("L. helpers")
check("day_complete: yesterday", day_complete(date(2026, 10, 29), UTC, _FakeDt.NOW), True)
check("day_complete: today is not over", day_complete(date(2026, 10, 30), UTC, _FakeDt.NOW), False)
nem = "100,NEM12,202610300100,UE,\n200,6400000000,E1E2,E1,E1,,M1,KWH,60,\n" \
    "300,20261024," + ",".join(["1.0"] * 24) + ",A,,,20261025010000,\n" \
    "200,6400000000,E1E2,E2,E2,,M1,KWH,60,\n" \
    "300,20261024," + ",".join(["0.5"] * 24) + ",A,,,20261025010000,\n" \
    "200,6400000000,B1,B1,B1,,M1,KWH,60,\n" \
    "300,20261024," + ",".join(["9.0"] * 24) + ",A,,,20261025010000,\n900\n"
channels = parse_nem12(nem)
aest = timezone(timedelta(hours=10))
got = import_hours(channels, date(2026, 10, 24), aest)
check("import_hours: a whole AEST day, every hour", len(got or []), 24)
check("import_hours: import channels added, export left out", {kwh for _, kwh in got}, {1.5})
check("import_hours: hours are UTC instants", got[0][0], datetime(2026, 10, 23, 14, tzinfo=UTC))
check("import_hours: a day it does not have", import_hours(channels, date(2026, 10, 25), aest), None)
check("import_hours: half a day is not enough (UTC day = two AEST days)", import_hours(channels, date(2026, 10, 24), UTC), None)
nulls = nem.replace(",A,,,20261025010000,\n200,6400000000,E1E2,E2", ",N,,,20261025010000,\n200,6400000000,E1E2,E2", 1)
check("import_hours: null readings are not used", import_hours(parse_nem12(nulls), date(2026, 10, 24), aest), None)
check("market_days: AEST day for an AEST day", market_days([date(2026, 10, 24)], aest), (date(2026, 10, 24), date(2026, 10, 24)))
check("market_days: a UTC day needs two AEST days", market_days([date(2026, 10, 24)], UTC), (date(2026, 10, 24), date(2026, 10, 25)))
check("market_days: none", market_days([], UTC), None)
check("MARKET_TZ is +10", MARKET_TZ.utcoffset(None), timedelta(hours=10))

print("M. a day Origin skipped is filled from United Energy")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
origin.missing_days = {24}
link = FakeLink()
c = make(store, origin, None, united_energy=link)
run(c._async_backfill())
own = store.snapshot(OWN)
check("every day 20-29 has rows", sorted(own), day_hours(20, 21, 22, 23, 24, 25, 26, 27, 28, 29))
check("day 24 is United Energy's", {r["state"] for h, r in own.items() if h.day == 24}, {UE_KWH})
check("other days are Origin's", all(abs(r["state"] - origin.wh(h) / 1000) < 1e-9 for h, r in own.items() if h.day != 24), True)
check("sums continuous across the filled day", continuous(own), True)
check("United Energy asked only for day 24", link.asked, [[date(2026, 10, 24)]])
cost = store.snapshot(OWN_COST)
check("filled hours add nothing to cost", {r["state"] for h, r in cost.items() if h.day == 24}, {0.0})

print("N. Origin's data for a filled day turns up later: not imported")
origin.missing_days = set()
origin.wh = lambda h: 999  # anything Origin sends now would stand out
origin.last = hr(30, 5)
store.writes.clear()
link.asked.clear()
run(c._async_import_recent())
own = store.snapshot(OWN)
check("day 24 still United Energy's", {r["state"] for h, r in own.items() if h.day == 24}, {UE_KWH})
check("United Energy not asked again", link.asked, [])
check("Origin's revised values not applied to days it already had", all(r["state"] != 0.999 for h, r in own.items() if h < hr(30, 0)), True)
check("nothing rewritten before the new hours", [w for w in store.writes if w[1] < hr(30, 0)], [])
check("sums still continuous", continuous(own), True)
check("new hours of day 30 added from Origin", [h for h in own if h >= hr(30, 0)], hours(hr(30, 0), hr(30, 5)))

print("O. a manual day Origin also has no data for: nothing at all")
store = Store()
manual_series(store, hr(20, 0), hr(30, 9), {hr(24, 12): 30.0})
origin = FakeOrigin(hr(20, 0), hr(29, 23))
origin.missing_days = {24, 26}
link = FakeLink()
c = make(store, origin, MANUAL, united_energy=link)
run(c._async_backfill())
own = store.snapshot(OWN)
check("manual day 24 has no rows", [h for h in own if h.day == 24], [])
check("day 26 filled from United Energy", {r["state"] for h, r in own.items() if h.day == 26}, {UE_KWH})
check("United Energy never asked for the manual day", link.asked, [[date(2026, 10, 26)]])
check("sums continuous", continuous(own), True)

print("P. Origin stalled: finished days are filled from United Energy straight away")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(26, 23))  # nothing after the 26th
link = FakeLink()
c = make(store, origin, None, united_energy=link)
run(c._async_backfill())
own = store.snapshot(OWN)
check("27th-29th filled from United Energy at once; today (not over) not", sorted({h.day for h in own if h.day > 26}), [27, 28, 29])
origin.last = hr(30, 5)  # Origin catches up, including the days United Energy filled
origin.wh = lambda h: 999
store.writes.clear()
run(c._async_import_recent())
own = store.snapshot(OWN)
check("days United Energy filled are not overridden by Origin", {r["state"] for h, r in own.items() if 27 <= h.day <= 29}, {UE_KWH})
check("today's new hours come from Origin", [h for h in own if h.day == 30], hours(hr(30, 0), hr(30, 5)))
check("sums continuous", continuous(own), True)

print("Q. United Energy does not have the day yet, then does")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
origin.missing_days = {25}
link = FakeLink(has_days=set())
c = make(store, origin, None, united_energy=link)
run(c._async_backfill())
check("no rows for day 25 yet", [h for h in store.snapshot(OWN) if h.day == 25], [])
link.has_days = None
run(c._async_import_recent())
own = store.snapshot(OWN)
check("next poll fills day 25", {r["state"] for h, r in own.items() if h.day == 25}, {UE_KWH})
check("and the days after it are re-summed continuously", continuous(own), True)

print("R. United Energy not signed in (or session ended): Origin only")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
origin.missing_days = {24}
link = FakeLink(usable=False)
c = make(store, origin, None, united_energy=link)
run(c._async_backfill())
check("the gap stays empty", [h for h in store.snapshot(OWN) if h.day == 24], [])
check("United Energy not asked", link.asked, [])
link.usable = True  # signed in again later
run(c._async_import_recent())
own = store.snapshot(OWN)
check("after signing in, the gap is filled", {r["state"] for h, r in own.items() if h.day == 24}, {UE_KWH})
check("later days' usage unchanged, only their running sums moved", all(abs(r["state"] - origin.wh(h) / 1000) < 1e-9 for h, r in own.items() if h.day > 24), True)
check("sums continuous", continuous(own), True)

print("S. Origin had a day, then later reports nothing for it: left alone")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(29, 23))
link = FakeLink()
c = make(store, origin, None, united_energy=link)
run(c._async_backfill())
before = store.snapshot(OWN)
origin.missing_days = {26}
store.writes.clear()
run(c._async_import_recent())
check("United Energy not asked for a day that has data", link.asked, [])
check("nothing changed", store.snapshot(OWN), before)
check("nothing written", store.writes, [])

print("U. Manual mode: a button replaces the whole day and re-sums the days after")
store = Store()
origin = FakeOrigin(hr(20, 0), hr(27, 0))  # the Friday case: only 12-1am of the 27th
c0 = make(store, origin, None)
run(c0._async_backfill())
origin.last = hr(29, 23)
link = FakeLink()
c = make(store, origin, None, united_energy=link)
c.manual_mode = True
n = run(c.async_import_day(date(2026, 10, 27), "united_energy"))
own = store.snapshot(OWN)
check("24 hours written", n, 24)
check("the whole 27th is United Energy's, including 12-1am", {r["state"] for h, r in own.items() if h.day == 27}, {UE_KWH})
check("days before untouched", all(abs(r["state"] - origin.wh(h) / 1000) < 1e-9 for h, r in own.items() if h.day < 27), True)
check("sums continuous", continuous(own), True)
n = run(c.async_import_day(date(2026, 10, 27), "origin"))
own = store.snapshot(OWN)
check("Origin button: the whole 27th is now Origin's", all(abs(r["state"] - origin.wh(h) / 1000) < 1e-9 for h, r in own.items() if h.day == 27), True)
check("Origin button: cost comes back", all(r["state"] == 0.3 for h, r in store.snapshot(OWN_COST).items() if h.day == 27), True)
check("sums continuous", continuous(own), True)
# replacing a day in the middle re-sums everything after it
run(c.async_import_day(date(2026, 10, 28), "origin"))
run(c.async_import_day(date(2026, 10, 25), "united_energy"))
own = store.snapshot(OWN)
check("a middle day replaced", {r["state"] for h, r in own.items() if h.day == 25}, {UE_KWH})
check("later days keep their usage", all(abs(r["state"] - origin.wh(h) / 1000) < 1e-9 for h, r in own.items() if h.day in (26, 27, 28)), True)
check("and their totals follow on", continuous(own), True)
origin.missing_days = {29}
try:
    run(c.async_import_day(date(2026, 10, 29), "origin"))
    check("Origin without the day: refused", "accepted", "HomeAssistantError")
except HomeAssistantError:
    check("Origin without the day: refused", "HomeAssistantError", "HomeAssistantError")
check("...and nothing written for it", [h for h in store.snapshot(OWN) if h.day == 29], [])
try:
    run(c.async_import_day(date(2026, 10, 30), "united_energy"))
    check("today: refused", "accepted", "HomeAssistantError")
except HomeAssistantError:
    check("today: refused", "HomeAssistantError", "HomeAssistantError")
link.usable = False
try:
    run(c.async_import_day(date(2026, 10, 29), "united_energy"))
    check("not signed in: refused", "accepted", "HomeAssistantError")
except HomeAssistantError:
    check("not signed in: refused", "HomeAssistantError", "HomeAssistantError")

print("V. Origin is down: United Energy still fills, the poll fails, polling goes on")


def origin_down(c, err):
    async def _api():
        raise err
    c._async_api = _api
    c.config_entry.data = {coord.CONF_BACKFILL_COMPLETE: True}
    c.config_entry.async_start_reauth = MagicMock()


def poll(c):
    try:
        run(c._async_update_data())
        return "returned"
    except UpdateFailed:
        return "UpdateFailed"
    except ConfigEntryAuthFailed:
        return "ConfigEntryAuthFailed"


store = Store()
origin = FakeOrigin(hr(20, 0), hr(27, 23))
run(make(store, origin, None)._async_backfill())
link = FakeLink()
c = make(store, origin, None, united_energy=link)
origin_down(c, ConfigEntryAuthFailed("access_denied"))
before = store.snapshot(OWN)
check("revoked session: the poll fails as UpdateFailed (keeps polling)", poll(c), "UpdateFailed")
check("...and the re-auth prompt is opened", c.config_entry.async_start_reauth.called, True)
own = store.snapshot(OWN)
check("days 28 and 29 filled from United Energy", {r["state"] for h, r in own.items() if h.day in (28, 29)}, {UE_KWH})
check("today (30th, not over) not filled", [h for h in own if h.day == 30], [])
check("Origin's days untouched", all(own[h] == r for h, r in before.items()), True)
check("sums continuous", continuous(own), True)
link.asked.clear()
store.writes.clear()
check("next poll: still failing", poll(c), "UpdateFailed")
check("...filled days are not written again", store.writes, [])

store = Store()
run(make(store, origin, None)._async_backfill())
link = FakeLink()
c = make(store, origin, None, united_energy=link)
origin_down(c, UpdateFailed("Error connecting to Origin Energy"))
check("Origin unreachable: UpdateFailed", poll(c), "UpdateFailed")
check("...no re-auth prompt for a connection error", c.config_entry.async_start_reauth.called, False)
check("...United Energy still filled 28-29", {r["state"] for h, r in store.snapshot(OWN).items() if h.day in (28, 29)}, {UE_KWH})

store = Store()
run(make(store, origin, None)._async_backfill())
before = store.snapshot(OWN)
link = FakeLink(usable=False)
c = make(store, origin, None, united_energy=link)
origin_down(c, ConfigEntryAuthFailed("access_denied"))
check("not signed in to United Energy: UpdateFailed", poll(c), "UpdateFailed")
check("...nothing written", store.snapshot(OWN), before)

store = Store()
run(make(store, origin, None)._async_backfill())
before = store.snapshot(OWN)
link = FakeLink()
c = make(store, origin, None, united_energy=link)
c.manual_mode = True
origin_down(c, ConfigEntryAuthFailed("access_denied"))
check("Manual mode, Origin down: UpdateFailed", poll(c), "UpdateFailed")
check("...nothing imported automatically", (store.snapshot(OWN) == before, link.asked), (True, []))

print()
if FAILURES:
    print(f"{FAILURES} check(s) FAILED")
    sys.exit(1)
print("all checks passed")
