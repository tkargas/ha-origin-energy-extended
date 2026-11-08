"""Which days already have manually-entered data, so Origin's can skip them.

Some people keep a statistic of hand-entered readings for the same meter
(an entity such as ``sensor.electricity_meter_total``). For any local day on
which that statistic recorded consumption, Origin's data for the same day
must not be added alongside it, or the Energy dashboard counts the day
twice. Every other day -- before, after, or in a gap between manual days --
is added as normal. Origin's data for a manual day may be fetched, but it is
never written, and the manual statistic itself is only ever read.

"Has manual data" means a non-zero change in the manual statistic during that
local day. A statistic that is still being recorded (a live sensor adds a row
every hour) has rows for every hour, but on days nobody entered anything
those rows carry no change, so they do not count.

Kept free of Home Assistant imports so it can be tested on its own
(tools/test_manual_days_unit.py).
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone, tzinfo
from typing import Any

# An entity ("sensor.electricity_meter_total") or an external statistic
# ("origin_energy:123_energy_consumption"): lowercase letters, digits and
# underscores either side of a single '.' or ':'.
_STATISTIC_ID_RE = re.compile(r"^[a-z0-9_]+[.:][a-z0-9_]+$")

# Changes smaller than this are rounding noise, not an entry.
MIN_CHANGE = 1e-6


def parse_statistic_id(value: Any) -> str | None:
    """Tidy a user-entered statistic id. None for blank, ValueError if malformed."""
    if value is None:
        return None
    text = str(value).strip().lower()
    if not text:
        return None
    if not _STATISTIC_ID_RE.match(text):
        raise ValueError(f"Not a valid statistic id: {value!r}")
    return text


def configured_statistic_id(options: Mapping[str, Any], key: str) -> str | None:
    """The manual statistic id from stored options, ignoring anything unusable.

    Options survive hand-edited .storage files and downgrades, so a bad
    value means "no manual statistic" rather than an exception on every poll.
    """
    try:
        return parse_statistic_id(options.get(key))
    except ValueError:
        return None


def local_day(moment: datetime, tz: tzinfo) -> date:
    """The calendar day `moment` falls on in `tz`."""
    return moment.astimezone(tz).date()


def days_with_manual_data(
    rows: Iterable[Mapping[str, Any]] | None, tz: tzinfo
) -> frozenset[date]:
    """Local days on which the manual statistic changed.

    `rows` is ``statistics_during_period(..., "hour", None, {"change"})``
    output for the manual statistic: dicts with a ``start`` timestamp and a
    ``change``.
    """
    days: set[date] = set()
    for row in rows or ():
        change = row.get("change")
        if change is None or abs(float(change)) < MIN_CHANGE:
            continue
        start = datetime.fromtimestamp(float(row["start"]), tz=timezone.utc)
        days.add(local_day(start, tz))
    return frozenset(days)


@dataclass(frozen=True)
class ManualReading:
    """Where the manual statistic's reading last moved, and what has crept in since."""

    day: date  # the last local day on which the reading itself changed
    state: float  # the reading now (the statistic's latest state)
    # Growth in the statistic's running sum after that day. Normally zero,
    # because a reading that moves is what moves the sum; it is non-zero when
    # usage was added to the statistic without the sensor moving (a statistic
    # adjusted or added by hand).
    sum_after: float


def last_reading_change(
    rows: Iterable[Mapping[str, Any]] | None, tz: tzinfo
) -> ManualReading | None:
    """The last local day the manual statistic's reading changed.

    `rows` is ``statistics_during_period(..., "hour", None, {"state", "sum"})``
    output, oldest first. A day counts when its closing state differs from the
    previous day's, so a state that blips within a day and comes back (as an
    added statistic can) is not mistaken for a new reading. None when the
    reading never changed.
    """
    days: dict[date, tuple[float, float]] = {}  # day -> (closing state, closing sum)
    state_now: float | None = None
    sum_now: float | None = None
    for row in sorted(rows or (), key=lambda r: float(r["start"])):
        state, total = row.get("state"), row.get("sum")
        if state is None:
            continue
        start = datetime.fromtimestamp(float(row["start"]), tz=timezone.utc)
        closing_sum = float(total) if total is not None else 0.0
        days[local_day(start, tz)] = (float(state), closing_sum)
        state_now, sum_now = float(state), closing_sum

    last_day: date | None = None
    previous: float | None = None
    for day in sorted(days):
        state = days[day][0]
        if previous is not None and abs(state - previous) >= MIN_CHANGE:
            last_day = day
        previous = state
    if last_day is None or state_now is None or sum_now is None:
        return None
    return ManualReading(last_day, state_now, sum_now - days[last_day][1])


def end_of_local_day(day: date, tz: tzinfo) -> datetime:
    """The instant `day` ends in `tz` (the next local midnight), as UTC."""
    return datetime.combine(day + timedelta(days=1), time(0), tzinfo=tz).astimezone(
        timezone.utc
    )


def expand_to_local_days(
    start: datetime, end: datetime, tz: tzinfo
) -> tuple[datetime, datetime]:
    """Widen [start, end] to whole local days, as UTC instants.

    A manual entry anywhere in a day covers all of it, so the manual
    statistic has to be read for every day the import touches, not just the
    hours inside the import's own range.
    """
    first = datetime.combine(start.astimezone(tz).date(), time(0), tzinfo=tz)
    last = datetime.combine(
        end.astimezone(tz).date() + timedelta(days=1), time(0), tzinfo=tz
    )
    return first.astimezone(timezone.utc), last.astimezone(timezone.utc)
