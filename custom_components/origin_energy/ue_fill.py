"""Filling days Origin has no data for from United Energy (the distributor).

Origin's usage feed sometimes has holes: a day that never arrives, or a feed
that stalls for days. The same meter's interval data is also published by the
distributor, United Energy, on its myEnergy portal. The rule, per local day
(12:00 am to 11:59 pm), checked again on every poll:

1. The manual statistic has data that day -> nothing is written.
2. The day already has data (from Origin or United Energy) -> nothing is
   changed. Hours already written keep their values; Origin's later
   revisions, and Origin's data for a day United Energy filled, are ignored.
3. Otherwise Origin is checked first, and its data is written if it has any.
4. If Origin has nothing, United Energy is checked, and its data is written
   once the day is over and United Energy has all of it.
5. If neither has it yet, both are checked again next poll.

When Origin cannot be reached at all, a poll still runs steps 1, 2 and 4:
every day is treated as one Origin has nothing for.

United Energy's hours are written into Origin's own consumption statistic so
the Energy dashboard sees one continuous series. United Energy gives no
prices, so those hours add nothing to the cost statistic.

Kept free of Home Assistant imports so it can be tested on its own
(tools/test_manual_days_unit.py).
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any

from .united_energy.const import MARKET_TZ

# A NEM12 hour whose readings are null ("N") is not a reading.
_NULL_QUALITY = "N"


def local_day_bounds(day: date, tz: tzinfo) -> tuple[datetime, datetime]:
    """The UTC instants a local day starts and ends (23/24/25 hours apart)."""
    start = datetime.combine(day, time(0), tzinfo=tz).astimezone(timezone.utc)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz).astimezone(
        timezone.utc
    )
    return start, end


def market_days(days: Iterable[date], tz: tzinfo) -> tuple[date, date] | None:
    """The inclusive range of NEM12 market days (AEST) covering these local days.

    During daylight saving a local day starts at 23:00 AEST the day before, so
    a local day can need two market days.
    """
    bounds = [local_day_bounds(day, tz) for day in days]
    if not bounds:
        return None
    first = min(start for start, _ in bounds).astimezone(MARKET_TZ).date()
    last = (max(end for _, end in bounds) - timedelta(seconds=1)).astimezone(MARKET_TZ).date()
    return first, last


def day_complete(day: date, tz: tzinfo, now: datetime) -> bool:
    """Whether a local day has ended (only whole days are taken from United Energy)."""
    return local_day_bounds(day, tz)[1] <= now


def describe_missing(channels: Mapping[str, Any], day: date, tz: tzinfo) -> str:
    """Say why import_hours found no whole day: for the import button's error."""
    if not channels:
        return "the portal returned no meter data at all for those dates"
    imports = {s: c for s, c in channels.items() if str(s)[:1].upper() == "E"}
    found = ", ".join(
        f"{s} ({min(c.days)} to {max(c.days)})" if c.days else f"{s} (no days)"
        for s, c in channels.items()
    )
    if not imports:
        return f"no import (E...) channel; the portal returned {found}"
    start, end = local_day_bounds(day, tz)
    missing: list[datetime] = []
    nulls: list[datetime] = []
    hour = start
    while hour < end:
        key = hour.astimezone(MARKET_TZ)
        for channel in imports.values():
            if key not in channel.hours:
                missing.append(hour)
                break
            if str(channel.quality.get(key, "")).upper()[:1] == _NULL_QUALITY:
                nulls.append(hour)
                break
        hour += timedelta(hours=1)
    parts = []
    if missing:
        parts.append(
            f"{len(missing)} hour(s) missing, first at "
            f"{missing[0].astimezone(tz):%d %b %H:%M}"
        )
    if nulls:
        parts.append(
            f"{len(nulls)} hour(s) with null readings, first at "
            f"{nulls[0].astimezone(tz):%d %b %H:%M}"
        )
    return f"{'; '.join(parts) or 'unknown'}; the portal returned {found}"


def import_hours(
    channels: Mapping[str, Any], day: date, tz: tzinfo
) -> list[tuple[datetime, float]] | None:
    """United Energy's hourly kWh for one local day, or None unless it has all of it.

    `channels` is parsed NEM12 (united_energy.nem12.parse_nem12): channels
    keyed by NMI suffix, each with `hours` ({AEST hour start: kWh}) and
    `quality` ({hour: flag}). Every import channel (suffix E..., e.g. general
    supply plus a controlled load) is added together; export (B...) is not
    consumption. A day missing any hour, or with null readings, is not used:
    a partial day would undercount and then never be corrected.
    """
    start, end = local_day_bounds(day, tz)
    wanted: list[datetime] = []
    hour = start
    while hour < end:
        wanted.append(hour)
        hour += timedelta(hours=1)

    imports = [
        channel
        for suffix, channel in channels.items()
        if str(suffix)[:1].upper() == "E"
    ]
    if not imports:
        return None

    out: list[tuple[datetime, float]] = []
    for hour in wanted:
        total = 0.0
        for channel in imports:
            key = hour.astimezone(MARKET_TZ)
            if key not in channel.hours:
                return None
            if str(channel.quality.get(key, "")).upper()[:1] == _NULL_QUALITY:
                return None
            total += float(channel.hours[key])
        out.append((hour, round(total, 6)))
    return out
