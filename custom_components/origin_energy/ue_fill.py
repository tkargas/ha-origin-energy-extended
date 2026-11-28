"""Filling days Origin has no data for from United Energy (the distributor).

Origin's usage feed sometimes has holes: a day that never arrives, or a feed
that stalls for days. The same meter's interval data is also published by the
distributor, United Energy, on its myEnergy portal. The rule, per local day:

1. The manual statistic has data that day -> nothing is written (manual wins).
2. The day was already filled from United Energy -> its United Energy hours
   are kept, and Origin's data for that day is never imported, even if it
   turns up later.
3. Origin has data for the day -> Origin's data is written, as before.
4. Origin has no data for the day -> United Energy's data is written, if the
   day is "due" (see united_energy_due) and United Energy has the whole day.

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

# How long after a day ends United Energy may be used for it while Origin has
# not yet published anything newer. Origin publishes each day in one batch
# that can land anywhere up to ~18 hours into the next day, and United Energy
# usually publishes overnight, so without a wait United Energy would win the
# race for nearly every day. When Origin has already published a later day,
# a missing day is a real gap and is filled straight away.
UNITED_ENERGY_WAIT = timedelta(hours=48)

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


def united_energy_due(
    day: date, tz: tzinfo, now: datetime, origin_watermark: datetime | None
) -> bool:
    """Whether a day with no Origin data should now be taken from United Energy.

    Only whole days that have ended. Straight away when Origin has published
    data past the end of the day (it skipped this one); otherwise once the
    day is UNITED_ENERGY_WAIT old, in case Origin's batch is just late.
    """
    _, end = local_day_bounds(day, tz)
    if end > now:
        return False
    if origin_watermark is not None and origin_watermark >= end:
        return True
    return now - end >= UNITED_ENERGY_WAIT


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


def dump_filled(filled: Mapping[date, list[tuple[datetime, float]]]) -> dict[str, list]:
    """Filled days in a JSON-safe form for storage."""
    return {
        day.isoformat(): [[hour.timestamp(), kwh] for hour, kwh in hours]
        for day, hours in sorted(filled.items())
    }


def load_filled(raw: Any) -> dict[date, list[tuple[datetime, float]]]:
    """Filled days back from storage, ignoring anything malformed."""
    out: dict[date, list[tuple[datetime, float]]] = {}
    if not isinstance(raw, dict):
        return out
    for key, hours in raw.items():
        try:
            day = date.fromisoformat(key)
            out[day] = [
                (datetime.fromtimestamp(float(ts), tz=timezone.utc), float(kwh))
                for ts, kwh in hours
            ]
        except (TypeError, ValueError):
            continue
    return out
