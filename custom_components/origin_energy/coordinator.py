"""DataUpdateCoordinator for Origin Energy.

Origin/Kraken hands us clean usage totals with real calendar dates
attached (not a live incrementing meter), so rather than faking a
continuously-increasing sensor, usage and cost are written directly into
Home Assistant's long-term statistics as an external source. That's the
mechanism the Energy dashboard expects for exactly this shape of data,
and is also what core's own `opower` integration (utility billing data)
does -- this coordinator follows the same pattern.
"""
from __future__ import annotations

import asyncio
import logging
import re
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone, tzinfo
from typing import TYPE_CHECKING, NoReturn
from zoneinfo import ZoneInfo

import aiohttp
from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.models import (
    StatisticData,
    StatisticMeanType,
    StatisticMetaData,
)
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    get_last_statistics,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfEnergy
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import EnergyConverter

from .api import (
    OriginEnergyApiClient,
    OriginEnergyApiError,
    UsageWindow,
    chunk_days,
    parse_api_datetime,
    pick_service,
)
from .auth import (
    OriginEnergyAuthError,
    OriginEnergySessionExpired,
    async_get_tokens,
    current_session_cookie,
    seed_session_cookie,
)
from .const import (
    CONF_AGREEMENT_ID,
    CONF_BACKFILL_COMPLETE,
    CONF_IMPORT_MODE,
    CONF_MANUAL_STATISTIC_ID,
    CONF_SESSION_COOKIE,
    CONF_TIME_UNIT,
    CONF_TIMEZONE,
    CONF_UPDATE_INTERVAL_HOURS,
    DEFAULT_TIME_UNIT,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    FIRST_RUN_HISTORY_DAYS,
    IMPORT_MODE_MANUAL,
    MAX_UPDATE_INTERVAL_HOURS,
    MIN_UPDATE_INTERVAL_HOURS,
    OVERLAP_DAYS,
)
from .manual_days import (
    configured_statistic_id,
    days_with_manual_data,
    end_of_local_day,
    expand_to_local_days,
    last_reading_change,
    local_day,
)
from .ue_fill import day_complete, local_day_bounds

if TYPE_CHECKING:
    from .united_energy_link import UnitedEnergyLink

_LOGGER = logging.getLogger(__name__)

type OriginEnergyConfigEntry = ConfigEntry["OriginEnergyCoordinator"]

# Origin declares the units it is answering in rather than fixing them, so
# convert from what the API actually says. Writing a wrong-magnitude value
# into long-term statistics is painful to undo, so an unrecognised unit is
# treated as a hard failure rather than guessed at.
ENERGY_TO_KWH = {"WATT_HOUR": 0.001, "KILOWATT_HOUR": 1.0, "MEGAWATT_HOUR": 1000.0}
COST_TO_DOLLARS = {"CENT": 0.01, "DOLLAR": 1.0}

# How far back to look for the statistic preceding a re-imported window.
# Comfortably longer than OVERLAP_DAYS so a daily poll always finds it.
BASELINE_LOOKBACK_DAYS = 30

# Statistics queries need a real start time (None is not accepted), and the
# meter total reads a series from its beginning.
EARLIEST_STATISTIC = datetime(2000, 1, 1, tzinfo=timezone.utc)

# Mint a new access token once the current one is within this of expiring.
# Tokens last an hour and a long backfill can outlive one, which would
# otherwise fail every remaining window with a 401.
TOKEN_REFRESH_MARGIN = timedelta(minutes=5)


def configured_update_interval(config_entry: ConfigEntry) -> timedelta:
    """Poll interval from the entry's options, clamped to the sane range.

    Clamped rather than trusted: the value reaches here from a stored
    options dict, which survives downgrades and hand-edited
    .storage files, and a zero or negative interval would spin the
    coordinator against Origin's API as fast as the event loop allows.
    """
    hours = config_entry.options.get(
        CONF_UPDATE_INTERVAL_HOURS, DEFAULT_UPDATE_INTERVAL_HOURS
    )
    try:
        hours = float(hours)
    except (TypeError, ValueError):
        hours = DEFAULT_UPDATE_INTERVAL_HOURS
    hours = min(max(hours, MIN_UPDATE_INTERVAL_HOURS), MAX_UPDATE_INTERVAL_HOURS)
    return timedelta(hours=hours)


def statistic_slug(value: str) -> str:
    """Reduce an identifier to the character set statistic IDs allow.

    Home Assistant validates external statistic IDs against
    ``[\\da-z_]+:[\\da-z_]+`` with no leading, trailing or doubled
    underscores, and rejects anything else outright. Origin's agreement IDs
    are plain digits on the accounts seen so far -- for which this is a
    no-op -- but nothing documents that, and a hyphen in someone else's ID
    would otherwise make every write raise.
    """
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return slug or "unknown"


@dataclass
class MeterTotal:
    """A running meter total built from the last manual reading plus Origin."""

    total: float
    # The manual statistic's reading and the local day it last moved on; both
    # None when there is no manual statistic (or its reading never moved), in
    # which case `total` is just everything Origin has reported.
    reading: float | None
    reading_day: date | None
    # Usage added to the manual statistic after `reading_day` without its
    # reading moving (a statistic added or adjusted by hand).
    manual_kwh: float
    # kWh Origin reported for the days after `reading_day`.
    origin_kwh: float


@dataclass
class OriginEnergyData:
    """What entities watching the coordinator read."""

    last_updated: datetime
    meter_total: MeterTotal | None = None


@dataclass
class _ImportCursor:
    """Running totals carried across query windows.

    Statistics store an absolute running sum per point, so an import has to
    walk forward in time accumulating totals. last_start also does the
    de-duplication: Origin's ranges are inclusive at both ends, so
    consecutive windows share a boundary point that must not be counted
    twice.
    """

    consumption_sum: float = 0.0
    cost_sum: float = 0.0
    last_start: datetime | None = None
    written: int = 0
    # Local days that already have manual data: nothing is written on those
    # days. `existing` holds the rows this series already has in the import
    # range as start -> (kWh, $, kWh sum, $ sum): those hours are never
    # changed, and the running sums carry on from them.
    skip_days: frozenset[date] = frozenset()
    skip_tz: tzinfo | None = None
    existing: dict[datetime, tuple[float, float, float, float]] = field(
        default_factory=dict
    )
    skipped: int = 0
    # Days filled from United Energy during this import.
    from_united_energy: int = 0


class OriginEnergyCoordinator(DataUpdateCoordinator[OriginEnergyData]):
    """Fetch usage from Origin Energy and feed it into HA statistics."""

    config_entry: OriginEnergyConfigEntry

    def __init__(self, hass: HomeAssistant, config_entry: OriginEnergyConfigEntry) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=config_entry,
            name=DOMAIN,
            update_interval=configured_update_interval(config_entry),
        )
        # No headers= here: Home Assistant replaces a session's default
        # headers with its own User-Agent right after construction, so
        # anything set here is silently dropped. The browser identity Origin's
        # WAF insists on is attached per request instead, in auth.py and api.py.
        self._session = async_create_clientsession(hass)
        seed_session_cookie(self._session, config_entry.data[CONF_SESSION_COOKIE])
        self.agreement_id: str = config_entry.data[CONF_AGREEMENT_ID]
        self.timezone = ZoneInfo(config_entry.data[CONF_TIMEZONE])
        self.time_unit: str = config_entry.data.get(CONF_TIME_UNIT, DEFAULT_TIME_UNIT)

        id_prefix = statistic_slug(self.agreement_id)
        self.consumption_statistic_id = f"{DOMAIN}:{id_prefix}_energy_consumption"
        self.cost_statistic_id = f"{DOMAIN}:{id_prefix}_energy_cost"

        self._manual_statistic_id = configured_statistic_id(
            config_entry.options, CONF_MANUAL_STATISTIC_ID
        )
        self._backfill_task: asyncio.Task[None] | None = None
        self.manual_mode = self._configured_manual_mode()
        # The day the import buttons pull in (Manual mode); set by the date
        # entity, which restores it across restarts. Defaults to yesterday.
        self.import_day: date = dt_util.now(self.timezone).date() - timedelta(days=1)
        # Set up by async_setup_entry: the optional United Energy fallback
        # for days Origin has no data for (see ue_fill.py).
        self.united_energy: UnitedEnergyLink | None = None
        # Guards the statistics import so a background backfill and a
        # scheduled update can't interleave and corrupt the running sums.
        self._import_lock = asyncio.Lock()
        self._access_token: str | None = None
        self._token_expires_at: datetime | None = None

    def async_adopt_update_interval(self) -> bool:
        """Take up a newly-configured poll interval. True if it changed.

        The caller needs the return value because this fires for *any*
        config entry write, and most of them are ours rather than the
        user's -- persisting a rolled session cookie, setting the
        backfill-complete flag. Reacting to those would re-anchor the
        poll schedule every time the cookie rotated.
        """
        interval = configured_update_interval(self.config_entry)
        if interval == self.update_interval:
            return False
        _LOGGER.debug(
            "Origin Energy poll interval changed from %s to %s",
            self.update_interval,
            interval,
        )
        self.update_interval = interval
        return True

    def _configured_manual_mode(self) -> bool:
        return self.config_entry.options.get(CONF_IMPORT_MODE) == IMPORT_MODE_MANUAL

    async def async_adopt_import_mode(self) -> bool:
        """Take up a newly-chosen Auto/Manual mode. True if it changed."""
        manual = self._configured_manual_mode()
        if manual == self.manual_mode:
            return False
        _LOGGER.debug("Origin Energy import mode is now %s", "manual" if manual else "auto")
        self.manual_mode = manual
        if manual and self._backfill_task is not None:
            # Manual means nothing is pulled in automatically, history included.
            self._backfill_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._backfill_task
            self._backfill_task = None
        return True

    def async_adopt_manual_statistic(self) -> bool:
        """Take up a newly-configured manual statistic. True if it changed.

        Nothing is cached beyond the id itself: the manual statistic is read
        on every import, so a changed id only needs a refresh to apply.
        """
        statistic_id = configured_statistic_id(
            self.config_entry.options, CONF_MANUAL_STATISTIC_ID
        )
        if statistic_id == self._manual_statistic_id:
            return False
        _LOGGER.debug(
            "Origin Energy manual statistic changed from %s to %s",
            self._manual_statistic_id,
            statistic_id,
        )
        self._manual_statistic_id = statistic_id
        return True

    async def async_reset_for_manual_statistic(self) -> None:
        """Drop Origin's own statistics and re-import them, skipping manual days.

        For when Origin's series already holds days that the manual statistic
        also covers: those rows can't be removed one at a time, and left alone
        they count twice on the Energy dashboard. Only Origin's two statistics
        are cleared -- never the manual one -- and everything cleared is
        re-fetchable from Origin.
        """
        own_ids = [self.consumption_statistic_id, self.cost_statistic_id]
        self.async_adopt_manual_statistic()
        if self._manual_statistic_id in own_ids:
            raise ValueError("The manual statistic cannot be Origin's own statistic")
        if self._manual_statistic_id is None:
            raise ValueError("Set a manual statistic first")

        if self._backfill_task is not None:
            self._backfill_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._backfill_task
            self._backfill_task = None

        async with self._import_lock:
            instance = get_instance(self.hass)
            instance.async_clear_statistics(own_ids)
            # Clearing is queued on the recorder rather than done in place,
            # and the signature for waiting on it has varied between
            # releases, so wait for the visible effect instead.
            for _ in range(60):
                rows = await instance.async_add_executor_job(
                    get_last_statistics,
                    self.hass,
                    1,
                    self.consumption_statistic_id,
                    True,
                    set(),
                )
                if not rows:
                    break
                await asyncio.sleep(0.5)
            else:
                raise TimeoutError("Timed out waiting for the statistics to clear")

        # Backfill again from the start, skipping the manual days.
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_BACKFILL_COMPLETE: False},
        )
        self.hass.async_create_task(self.async_request_refresh())

    async def async_close(self) -> None:
        """Stop the backfill before the entry finishes unloading.

        The session is deliberately left alone. Home Assistant registers an
        unload callback for any session created during config entry setup
        and detaches it itself; closing it here would be closing a session
        we don't own, which it warns about.
        """
        if self._backfill_task is not None:
            self._backfill_task.cancel()
            with suppress(asyncio.CancelledError):
                await self._backfill_task

    def _persist_rolled_cookie(self) -> None:
        """Save the session cookie back if Auth0 rolled its expiry forward.

        Auth0 re-issues the SSO cookie on each successful silent
        authorization, pushing its ~100-day expiry out again. Writing the new
        value back to the config entry is what lets a once-imported session
        renew itself indefinitely instead of hard-expiring.
        """
        cookie = current_session_cookie(self._session)
        if not cookie or cookie == self.config_entry.data[CONF_SESSION_COOKIE]:
            return
        _LOGGER.debug("Origin Energy session cookie refreshed, persisting")
        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_SESSION_COOKIE: cookie},
        )

    async def _async_api(self) -> OriginEnergyApiClient:
        """Return a client holding a currently-valid access token.

        Tokens last an hour, which a full history backfill can outlive, so
        the token is cached and re-minted as it nears expiry rather than
        being fetched once per update. The imported session cookie in the
        jar is what makes the silent exchange work.
        """
        now = dt_util.utcnow()
        if (
            self._access_token is not None
            and self._token_expires_at is not None
            and self._token_expires_at - now > TOKEN_REFRESH_MARGIN
        ):
            return OriginEnergyApiClient(self._session, self._access_token)

        try:
            tokens = await async_get_tokens(self._session)
        except OriginEnergySessionExpired as err:
            # Only a browser sign-in can fix this -- prompt the user to
            # re-import rather than retrying on a schedule forever.
            raise ConfigEntryAuthFailed(str(err)) from err
        except OriginEnergyAuthError as err:
            raise UpdateFailed(str(err)) from err
        except (aiohttp.ClientError, TimeoutError) as err:
            raise UpdateFailed(f"Error connecting to Origin Energy: {err}") from err

        self._access_token = tokens.access_token
        self._token_expires_at = now + timedelta(seconds=tokens.expires_in)
        self._persist_rolled_cookie()
        return OriginEnergyApiClient(self._session, self._access_token)

    async def _async_update_data(self) -> OriginEnergyData:
        """One poll.

        Origin being down (or its session revoked) must not stop United
        Energy: the entry stays loaded, a poll that cannot reach Origin
        still fills days from United Energy, and the poll schedule keeps
        running. So an Origin failure is never raised as ConfigEntryAuthFailed
        here (the coordinator stops polling after one); the re-auth prompt
        is started by hand and the poll then fails as UpdateFailed.
        """
        # Resolve auth up front so an expired session is noticed before any
        # of the import work.
        try:
            await self._async_api()
        except ConfigEntryAuthFailed as err:
            self.config_entry.async_start_reauth(self.hass)
            await self._async_origin_down(err)
        except UpdateFailed as err:
            await self._async_origin_down(err)

        meter_total = None
        if self.manual_mode:
            # Nothing is imported automatically: days come in only from the
            # import buttons. The meter total only reads statistics.
            with suppress(Exception):
                meter_total = await self._async_meter_total()
        elif self.config_entry.data.get(CONF_BACKFILL_COMPLETE):
            try:
                async with self._import_lock:
                    await self._async_import_recent()
            except ConfigEntryAuthFailed as err:
                self.config_entry.async_start_reauth(self.hass)
                await self._async_origin_down(err)
            except OriginEnergyApiError as err:
                await self._async_origin_down(err)
            except (aiohttp.ClientError, TimeoutError) as err:
                await self._async_origin_down(
                    UpdateFailed(f"Error connecting to Origin Energy: {err}")
                )
            meter_total = await self._async_meter_total()
        else:
            # A first backfill is one query per week of history; running it
            # inline would block Home Assistant's startup for minutes on a
            # long-standing account.
            self._start_backfill()

        return OriginEnergyData(
            last_updated=dt_util.utcnow(), meter_total=meter_total
        )

    async def _async_origin_down(self, err: Exception) -> NoReturn:
        """Origin could not be reached: fill from United Energy, then fail the poll.

        Days are filled exactly as when Origin is reachable but has nothing
        for them (see ue_fill.py): only days with no data at all, no manual
        data, that are over and that United Energy has in full. Once written
        they are kept, even if Origin has the day when it comes back.
        """
        _LOGGER.warning("Origin Energy could not be reached: %s", err)
        if (
            not self.manual_mode
            and self.config_entry.data.get(CONF_BACKFILL_COMPLETE)
            and self._united_energy_usable()
        ):
            try:
                async with self._import_lock:
                    await self._async_import_united_energy_only()
            except Exception as ue_err:  # noqa: BLE001 - Origin's error is the one to report
                _LOGGER.warning(
                    "Could not fill from United Energy while Origin is down: %s", ue_err
                )
        raise UpdateFailed(str(err)) from err

    async def _async_import_united_energy_only(self) -> None:
        """The recent days, with nothing from Origin: United Energy fills what is empty."""
        last_stat = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, self.consumption_statistic_id, True, set()
        )
        if not last_stat:
            return  # no series to continue: wait for Origin's first import
        last_point = dt_util.utc_from_timestamp(
            last_stat[self.consumption_statistic_id][0]["start"]
        )
        now = dt_util.now(self.timezone)
        start = last_point - timedelta(days=OVERLAP_DAYS)
        start = expand_to_local_days(start, start, self.timezone)[0]
        end = now + timedelta(minutes=1)
        cursor = await self._async_baseline_cursor(start)
        if cursor is None:
            consumption_sum, cost_sum = await self._async_sums_at(last_point)
            cursor = _ImportCursor(consumption_sum, cost_sum, last_point)
            start = last_point
        cursor = await self._async_import(start, end, cursor, use_origin=False)
        if not cursor.from_united_energy:
            _LOGGER.debug("United Energy had no new whole days to fill while Origin is down")

    # ------------------------------------------------------------------
    # History backfill
    # ------------------------------------------------------------------

    def _start_backfill(self) -> None:
        """Kick off the history import without holding up setup."""
        if self._backfill_task is not None and not self._backfill_task.done():
            return
        _LOGGER.debug("Starting Origin Energy history backfill in the background")
        self._backfill_task = self.config_entry.async_create_background_task(
            self.hass, self._async_backfill(), name=f"{DOMAIN} history backfill"
        )

    async def _async_backfill(self) -> None:
        """Import all available history, oldest first, then mark it done.

        Only on success is CONF_BACKFILL_COMPLETE set, so a run interrupted
        by a restart simply starts over next time rather than leaving a
        permanent hole. Re-importing is idempotent: statistics are keyed by
        start time and the sums are re-derived from the same origin.
        """
        try:
            async with self._import_lock:
                start = await self._async_history_start()
                _LOGGER.debug("Backfilling Origin Energy usage from %s", start)
                cursor = await self._async_import(
                    start, dt_util.now(self.timezone), _ImportCursor()
                )
        except asyncio.CancelledError:
            raise
        except ConfigEntryAuthFailed as err:
            # Nothing here can raise this into the coordinator's own
            # machinery, so the re-auth flow has to be started by hand.
            _LOGGER.warning("Origin Energy backfill needs re-authentication: %s", err)
            self.config_entry.async_start_reauth(self.hass)
            return
        except Exception as err:  # noqa: BLE001 - retried on the next update
            _LOGGER.warning(
                "Origin Energy history backfill failed, will retry: %s", err
            )
            return

        self.hass.config_entries.async_update_entry(
            self.config_entry,
            data={**self.config_entry.data, CONF_BACKFILL_COMPLETE: True},
        )
        _LOGGER.info(
            "Origin Energy history backfill complete, %d points imported",
            cursor.written,
        )
        # The meter total is only worked out on a poll after the backfill, so
        # ask for one now rather than leaving it blank until the next interval.
        self.hass.async_create_task(self.async_request_refresh())

    async def _async_history_start(self) -> datetime:
        """Earliest instant worth asking for.

        Usage data begins when the agreement does, and earlier windows come
        back as buckets of MISSING points rather than as an error, so
        validFrom is the real floor. FIRST_RUN_HISTORY_DAYS only caps
        accounts that have been running longer than we care to import.
        """
        cap = dt_util.now(self.timezone) - timedelta(days=FIRST_RUN_HISTORY_DAYS)
        try:
            api = await self._async_api()
            services = await api.async_get_services()
        except OriginEnergyApiError as err:
            _LOGGER.debug("Could not read service validity (%s), using cap", err)
            return cap

        service = pick_service(services, self.agreement_id)
        valid_from = parse_api_datetime((service or {}).get("validFrom"))
        if valid_from is None:
            return cap
        return max(valid_from, cap)

    # ------------------------------------------------------------------
    # Incremental update
    # ------------------------------------------------------------------

    async def _async_import_recent(self) -> None:
        """Extend the statistics with whatever has been published since."""
        last_stat = await get_instance(self.hass).async_add_executor_job(
            get_last_statistics, self.hass, 1, self.consumption_statistic_id, True, set()
        )
        if not last_stat:
            if self._manual_statistic_id is not None:
                # With a manual statistic an empty series after a finished
                # backfill usually means every day Origin had was already
                # covered by manual data. Re-running the whole history on
                # every poll would just fetch it all again to skip it, so
                # take only the recent window.
                _LOGGER.debug("No Origin Energy statistics yet, importing recent days")
                now = dt_util.now(self.timezone)
                await self._async_import(
                    now - timedelta(days=OVERLAP_DAYS + 2),
                    now + timedelta(minutes=1),
                    _ImportCursor(),
                )
                return
            # The backfill was marked complete but produced nothing (a brand
            # new agreement with no readings yet). Try again from scratch.
            _LOGGER.debug("No Origin Energy statistics yet, re-running backfill")
            self._start_backfill()
            return

        last_point = dt_util.utc_from_timestamp(
            last_stat[self.consumption_statistic_id][0]["start"]
        )

        # Ask the API where real data currently ends. Anchoring the overlap
        # to that watermark rather than to wall-clock now means late-arriving
        # data still gets covered.
        now = dt_util.now(self.timezone)
        api = await self._async_api()
        probe = await api.async_get_usage(
            self.agreement_id, now - timedelta(days=2), now, self.time_unit
        )
        last_reading = probe.last_reading_date
        if last_reading is not None:
            _LOGGER.debug(
                "Origin Energy data available to %s, imported to %s",
                last_reading,
                last_point,
            )

        anchor = min(last_point, last_reading) if last_reading else last_point
        start = anchor - timedelta(days=OVERLAP_DAYS)
        # From a local midnight: each day comes from one source or the other,
        # so the import has to see the whole of every day it touches.
        start = expand_to_local_days(start, start, self.timezone)[0]
        end = max(last_reading or now, last_point) + timedelta(minutes=1)
        if self._united_energy_usable():
            # Days past where Origin's data ends may be United Energy's to fill.
            end = max(end, now + timedelta(minutes=1))

        cursor = await self._async_baseline_cursor(start)
        if cursor is None:
            # Couldn't establish what the sums were before the overlap
            # window, so re-deriving them would corrupt the series. Fall
            # back to appending only what is genuinely new.
            _LOGGER.debug("No baseline before %s, appending new points only", start)
            consumption_sum, cost_sum = await self._async_sums_at(last_point)
            cursor = _ImportCursor(consumption_sum, cost_sum, last_point)
            start = last_point

        cursor = await self._async_import(start, end, cursor)
        if not cursor.written:
            _LOGGER.debug("No new Origin Energy usage data since last update")

    async def _async_baseline_cursor(self, start: datetime) -> _ImportCursor | None:
        """Sums as of the last statistic strictly before `start`.

        Re-importing a window means recomputing every sum from there
        forward, which has to continue from whatever preceded it. Returns
        None when no preceding statistic can be found, since assuming zero
        would silently reset the series.
        """
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            start - timedelta(days=BASELINE_LOOKBACK_DAYS),
            start,
            {self.consumption_statistic_id, self.cost_statistic_id},
            "hour",
            None,
            {"sum"},
        )
        consumption_rows = rows.get(self.consumption_statistic_id) or []
        if not consumption_rows:
            return None

        cost_rows = rows.get(self.cost_statistic_id) or []
        return _ImportCursor(
            consumption_sum=float(consumption_rows[-1]["sum"]),
            cost_sum=float(cost_rows[-1]["sum"]) if cost_rows else 0.0,
            last_start=None,
        )

    async def _async_sums_at(self, instant: datetime) -> tuple[float, float]:
        """Running sums at a known-present statistic."""
        rows = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            instant,
            instant + timedelta(seconds=1),
            {self.consumption_statistic_id, self.cost_statistic_id},
            "hour",
            None,
            {"sum"},
        )

        def _sum(statistic_id: str) -> float:
            entries = rows.get(statistic_id) or []
            return float(entries[0]["sum"]) if entries else 0.0

        return _sum(self.consumption_statistic_id), _sum(self.cost_statistic_id)

    # ------------------------------------------------------------------
    # Manual data
    # ------------------------------------------------------------------

    async def _async_prepare_manual_days(
        self, start: datetime, end: datetime, cursor: _ImportCursor
    ) -> None:
        """Work out which days in `start`..`end` already have manual data.

        Raises rather than carrying on when the manual statistic is configured
        but holds nothing at all: a mistyped id is far more likely than an
        intentionally empty statistic, and importing as if there were no
        manual data would write over the days it was meant to protect.
        """
        statistic_id = self._manual_statistic_id
        if statistic_id is None:
            return
        instance = get_instance(self.hass)
        last = await instance.async_add_executor_job(
            get_last_statistics, self.hass, 1, statistic_id, True, set()
        )
        if not last:
            raise UpdateFailed(
                f"The manual statistic '{statistic_id}' has no data. Check the "
                "id in the Origin Energy options (Developer tools > Statistics "
                "lists the valid ids), or clear the option."
            )

        first, last_instant = expand_to_local_days(start, end, self.timezone)
        rows = await instance.async_add_executor_job(
            statistics_during_period,
            self.hass,
            first,
            last_instant,
            {statistic_id},
            "hour",
            None,
            {"change"},
        )
        cursor.skip_days = days_with_manual_data(
            rows.get(statistic_id), self.timezone
        )
        cursor.skip_tz = self.timezone
        if cursor.skip_days:
            _LOGGER.debug(
                "Origin Energy: skipping %d day(s) with manual data in %s..%s",
                len(cursor.skip_days),
                start,
                end,
            )

    async def _async_load_existing(
        self, start: datetime, end: datetime, cursor: _ImportCursor
    ) -> None:
        """Read the rows this series already has in the days `start`..`end` touches.

        An hour that already has a row is never changed: its usage and cost
        stay exactly as first written, whichever source they came from.
        """
        first, last_instant = expand_to_local_days(start, end, self.timezone)
        own = await get_instance(self.hass).async_add_executor_job(
            statistics_during_period,
            self.hass,
            first,
            last_instant,
            {self.consumption_statistic_id, self.cost_statistic_id},
            "hour",
            None,
            {"state", "sum"},
        )
        cost_by_start = {
            row["start"]: (float(row.get("state") or 0.0), float(row["sum"]))
            for row in own.get(self.cost_statistic_id) or []
        }
        cursor.existing = {}
        for row in own.get(self.consumption_statistic_id) or []:
            cost_state, cost_sum = cost_by_start.get(row["start"], (0.0, cursor.cost_sum))
            cursor.existing[dt_util.utc_from_timestamp(row["start"])] = (
                float(row.get("state") or 0.0),
                cost_state,
                float(row["sum"]),
                cost_sum,
            )

    # ------------------------------------------------------------------
    # Manual mode: replace one day from a chosen source
    # ------------------------------------------------------------------

    async def async_import_day(self, day: date, source: str) -> int:
        """Replace a whole local day with Origin's or United Energy's data.

        Used by the import buttons. Unlike the automatic import this does
        overwrite: every hour of the day takes the chosen source's value (an
        hour the source does not report becomes 0), and the running sums of
        every later row are recomputed so the totals after it stay right.
        The source must have the whole day, so a day is never replaced with
        part of one. Returns the number of hours written.
        """
        tz = self.timezone
        start, end = local_day_bounds(day, tz)
        if end > dt_util.utcnow():
            raise HomeAssistantError(f"{day} is not over yet")

        if source == "origin":
            try:
                api = await self._async_api()
                result = await api.async_get_usage(
                    self.agreement_id, start, end, self.time_unit
                )
            except (ConfigEntryAuthFailed, UpdateFailed, OriginEnergyApiError) as err:
                raise HomeAssistantError(f"Could not read Origin's data: {err}") from err
            except (aiohttp.ClientError, TimeoutError) as err:
                raise HomeAssistantError(f"Could not reach Origin Energy: {err}") from err
            points = [p for p in self._usable_points(result) if local_day(p[0], tz) == day]
            if not self._has_every_hour(day, {p[0] for p in points}):
                raise HomeAssistantError(
                    f"Origin does not have all of {day} (it has {len(points)} hour(s)); "
                    "nothing was changed"
                )
        elif source == "united_energy":
            link = self.united_energy
            if link is None or not link.usable:
                raise HomeAssistantError(
                    "Not signed in to United Energy. Sign in from Origin Energy > "
                    "Configure > Sign in to United Energy"
                )
            hours = await link.async_fetch_day(day, tz)
            # United Energy gives no prices.
            points = [(h, kwh, 0.0) for h, kwh in hours]
        else:
            raise HomeAssistantError(f"Unknown source {source}")

        async with self._import_lock:
            await self._async_replace_day(start, end, points)
        _LOGGER.info("Origin Energy: replaced %s with %s data", day, source)
        self.hass.async_create_task(self.async_request_refresh())
        return len(points)

    def _has_every_hour(self, day: date, hours: set[datetime]) -> bool:
        """Whether every hour of a local day is present.

        With DAILY data Origin gives one point per day, so any point counts.
        """
        if self.time_unit not in ("HOURLY", "HALF_HOURLY"):
            return bool(hours)
        start, end = local_day_bounds(day, self.timezone)
        hour = start
        while hour < end:
            if hour not in hours:
                return False
            hour += timedelta(hours=1)
        return True

    async def _async_replace_day(
        self,
        start: datetime,
        end: datetime,
        points: list[tuple[datetime, float, float]],
    ) -> None:
        """Write `points` as the whole of `start`..`end` and re-sum everything after."""
        instance = get_instance(self.hass)
        ids = {self.consumption_statistic_id, self.cost_statistic_id}
        before = await instance.async_add_executor_job(
            statistics_during_period,
            self.hass, EARLIEST_STATISTIC, start, ids, "hour", None, {"sum"},
        )
        cursor = _ImportCursor()
        rows = before.get(self.consumption_statistic_id) or []
        if rows:
            cursor.consumption_sum = float(rows[-1]["sum"])
        rows = before.get(self.cost_statistic_id) or []
        if rows:
            cursor.cost_sum = float(rows[-1]["sum"])

        after = await instance.async_add_executor_job(
            statistics_during_period,
            self.hass, start, None, ids, "hour", None, {"state", "sum"},
        )
        cost_by_start = {
            row["start"]: float(row.get("state") or 0.0)
            for row in after.get(self.cost_statistic_id) or []
        }
        new_starts = {p[0] for p in points}
        merged = list(points)
        for row in after.get(self.consumption_statistic_id) or []:
            moment = dt_util.utc_from_timestamp(row["start"])
            if moment in new_starts:
                continue
            if moment < end:
                # An hour of this day the source did not report: the day is
                # replaced whole, so it no longer counts.
                merged.append((moment, 0.0, 0.0))
            else:
                merged.append(
                    (
                        moment,
                        float(row.get("state") or 0.0),
                        cost_by_start.get(row["start"], 0.0),
                    )
                )
        merged.sort(key=lambda item: item[0])

        consumption_stats, cost_stats = self._accumulate(merged, cursor)
        if consumption_stats:
            consumption_metadata, cost_metadata = self._statistic_metadata()
            async_add_external_statistics(self.hass, consumption_metadata, consumption_stats)
            async_add_external_statistics(self.hass, cost_metadata, cost_stats)

    async def _async_meter_total(self) -> MeterTotal | None:
        """The manual statistic's reading plus the usage recorded since it moved.

        Nothing is written anywhere: this only reads the two statistics, so
        the Energy dashboard is unaffected. Two things can have been added
        since the reading last moved: usage put into the manual statistic by
        hand (its sum grew but the sensor did not), and Origin's days. Origin's
        statistic skips the days the manual one covers and carries its running
        sum straight across them, so what it gained after the reading's last
        day is its end sum minus its sum at the end of that day.
        """
        instance = get_instance(self.hass)
        # Statistics are written through the recorder's queue; let the rows
        # just imported land before reading them back. Not during startup:
        # the recorder only drains its queue once Home Assistant has finished
        # starting, and the first refresh runs inside setup, so waiting here
        # would stall startup until bootstrap times out. A total that is one
        # poll behind is better than that.
        if self.hass.is_running:
            with suppress(TimeoutError):
                async with asyncio.timeout(30):
                    await instance.async_block_till_done()
        last = await instance.async_add_executor_job(
            get_last_statistics,
            self.hass,
            1,
            self.consumption_statistic_id,
            True,
            {"sum"},
        )
        rows = last.get(self.consumption_statistic_id)
        if not rows:
            return None
        end_sum = float(rows[0]["sum"])

        reading: float | None = None
        reading_day: date | None = None
        manual_kwh = 0.0
        origin_kwh = end_sum
        if self._manual_statistic_id is not None:
            manual = await instance.async_add_executor_job(
                statistics_during_period,
                self.hass,
                EARLIEST_STATISTIC,
                None,
                {self._manual_statistic_id},
                "hour",
                None,
                {"state", "sum"},
            )
            entry = last_reading_change(
                manual.get(self._manual_statistic_id), self.timezone
            )
            if entry is not None:
                reading_day, reading = entry.day, entry.state
                manual_kwh = entry.sum_after
                before = await instance.async_add_executor_job(
                    statistics_during_period,
                    self.hass,
                    EARLIEST_STATISTIC,
                    end_of_local_day(reading_day, self.timezone),
                    {self.consumption_statistic_id},
                    "hour",
                    None,
                    {"sum"},
                )
                earlier = before.get(self.consumption_statistic_id)
                base = float(earlier[-1]["sum"]) if earlier else 0.0
                origin_kwh = max(end_sum - base, 0.0)

        return MeterTotal(
            total=(reading or 0.0) + manual_kwh + origin_kwh,
            reading=reading,
            reading_day=reading_day,
            manual_kwh=manual_kwh,
            origin_kwh=origin_kwh,
        )

    # ------------------------------------------------------------------
    # Shared import machinery
    # ------------------------------------------------------------------

    def _statistic_metadata(self) -> tuple[StatisticMetaData, StatisticMetaData]:
        consumption_metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="Origin Energy consumption",
            source=DOMAIN,
            statistic_id=self.consumption_statistic_id,
            unit_class=EnergyConverter.UNIT_CLASS,
            unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        )
        cost_metadata = StatisticMetaData(
            mean_type=StatisticMeanType.NONE,
            has_sum=True,
            name="Origin Energy cost",
            source=DOMAIN,
            statistic_id=self.cost_statistic_id,
            unit_class=None,
            unit_of_measurement=None,
        )
        return consumption_metadata, cost_metadata

    def _united_energy_usable(self) -> bool:
        link = self.united_energy
        return link is not None and link.usable

    async def _async_import(
        self,
        start: datetime,
        end: datetime,
        cursor: _ImportCursor,
        use_origin: bool = True,
    ) -> _ImportCursor:
        """Fetch `start`..`end` in windows, writing statistics a day at a time.

        With use_origin False (Origin is down) nothing is fetched from Origin:
        every day is written as if Origin had nothing for it.

        Origin caps a single query at a few days for sub-daily granularity,
        so long ranges are split. Each local day is written once every hour of
        it has been fetched, because which source a day comes from (manual,
        Origin or United Energy, see ue_fill.py) is decided for the whole day.
        Writing as days complete keeps memory flat over a multi-year backfill
        and lets the Energy dashboard fill in progressively.
        """
        await self._async_prepare_manual_days(start, end, cursor)
        await self._async_load_existing(start, end, cursor)
        window = timedelta(days=chunk_days(self.time_unit))
        window_start = start
        pending: list[tuple[datetime, float, float]] = []
        next_day = local_day(start, self.timezone)

        if not use_origin:
            await self._async_write_days(
                next_day, local_day(end, self.timezone) + timedelta(days=1), start, [], cursor
            )
            window_start = end

        while window_start < end:
            window_end = min(window_start + window, end)
            # Re-resolved per window: a long backfill outlives one token.
            api = await self._async_api()
            result = await api.async_get_usage(
                self.agreement_id, window_start, window_end, self.time_unit
            )
            pending.extend(self._usable_points(result))

            window_start = window_end
            # Every day before the one this window ends in has now been
            # fetched in full; after the last window, all of them have.
            stop_day = local_day(window_end, self.timezone)
            if window_start >= end:
                stop_day += timedelta(days=1)
            pending = await self._async_write_days(
                next_day, stop_day, start, pending, cursor
            )
            next_day = max(next_day, stop_day)

        if cursor.from_united_energy:
            _LOGGER.info(
                "Origin Energy: %d day(s) Origin had no data for were filled "
                "from United Energy",
                cursor.from_united_energy,
            )
        return cursor

    @staticmethod
    def _usable_points(
        result: UsageWindow,
    ) -> list[tuple[datetime, float, float]]:
        """One window's data points as (start, kWh, dollars), in time order."""
        energy_scale = _scale(ENERGY_TO_KWH, result.consumption_unit, "WATT_HOUR", "energy")
        cost_scale = _scale(COST_TO_DOLLARS, result.cost_unit, "CENT", "cost")

        usable: list[tuple[datetime, float, float]] = []
        for point in result.points:
            if point.get("totalConsumedEnergy") is None:
                # A MISSING bucket: either past lastReadingDate or a real
                # gap in the meter data. Both are padded out as full
                # buckets of nulls rather than being omitted.
                continue

            # Use Origin's own startDate as-is: HOURLY points arrive snapped
            # to the clock hour with the correct local offset (including the
            # half-hour offsets used by SA/NT), which is exactly the
            # alignment HA's statistics table wants.
            start = dt_util.parse_datetime(point["startDate"])
            if start is None:
                continue
            usable.append(
                (
                    start,
                    point["totalConsumedEnergy"] * energy_scale,
                    (point.get("totalCost") or 0) * cost_scale,
                )
            )

        # The gateway is asked for START_DATE_ASC and honours it, but the
        # running sums are only correct in chronological order, and ISO
        # strings stop sorting chronologically at the end of daylight
        # saving: 02:00+11:00 and the 02:00+10:00 an hour later compare the
        # wrong way round as text. Sorting the parsed instants costs
        # nothing and removes the dependency entirely.
        usable.sort(key=lambda item: item[0])
        return usable

    async def _async_write_days(
        self,
        first_day: date,
        stop_day: date,
        import_start: datetime,
        pending: list[tuple[datetime, float, float]],
        cursor: _ImportCursor,
    ) -> list[tuple[datetime, float, float]]:
        """Write the local days first_day..stop_day (exclusive). Returns the rest of `pending`.

        Per local day (see ue_fill.py):
          * a day with manual data: nothing is written;
          * an hour that already has a row is never changed, whichever source
            wrote it -- Origin's later revisions are not applied either;
          * hours with no row are added from Origin;
          * a day with no rows at all and nothing from Origin is taken from
            United Energy, when signed in, once the day is over and United
            Energy has all of it. Until one of them has it, both are checked
            again on every poll.
        The only thing ever rewritten is the running sum of rows after a gap
        that has just been filled, so totals after it stay right; the usage
        recorded for those hours is not changed.
        """
        tz = self.timezone
        by_day: dict[date, list[tuple[datetime, float, float]]] = {}
        rest: list[tuple[datetime, float, float]] = []
        for point in pending:
            day = local_day(point[0], tz)
            if day < stop_day:
                by_day.setdefault(day, []).append(point)
            else:
                rest.append(point)

        days: list[date] = []
        day = first_day
        while day < stop_day:
            days.append(day)
            day += timedelta(days=1)
        if not days:
            return rest

        wanted_days = set(days)
        kept_by_day: dict[date, dict[datetime, tuple[float, float, float, float]]] = {}
        for start, row in cursor.existing.items():
            day = local_day(start, tz)
            if day in wanted_days:
                kept_by_day.setdefault(day, {})[start] = row

        link = self.united_energy
        new_fill: dict[date, list[tuple[datetime, float]]] = {}
        if self._united_energy_usable():
            now = dt_util.utcnow()
            wanted = [
                d
                for d in days
                if d not in cursor.skip_days
                and not kept_by_day.get(d)
                and not by_day.get(d)
                and day_complete(d, tz, now)
            ]
            if wanted:
                assert link is not None
                new_fill = await link.async_hours_for_days(wanted, tz)

        # Hours from before the import range are already in the series.
        first_hour = import_start.replace(minute=0, second=0, microsecond=0)
        consumption_stats: list[StatisticData] = []
        cost_stats: list[StatisticData] = []
        for day in days:
            origin_points = by_day.get(day, [])
            if day in cursor.skip_days:
                # Manual data wins for the whole day. If this series already
                # has rows in the day, the running sums carry on from its last
                # one so the hours written after it stay continuous.
                self._carry_existing_sums(day, cursor)
                cursor.skipped += len(origin_points)
                continue

            kept = kept_by_day.get(day, {})
            if day in new_fill:
                # United Energy gives no prices: these hours add no cost.
                points = [(h, kwh, 0.0) for h, kwh in new_fill[day] if h >= first_hour]
                cursor.from_united_energy += 1
            else:
                points = [(h, row[0], row[1]) for h, row in kept.items()]
                for point in origin_points:
                    if point[0] in kept:
                        cursor.skipped += 1  # already has data: left alone
                    else:
                        points.append(point)
                points.sort(key=lambda item: item[0])

            for start, consumption_kwh, cost_dollars in points:
                # Skips both the boundary point shared with the previous
                # window and anything already imported.
                if cursor.last_start is not None and start <= cursor.last_start:
                    continue
                cursor.consumption_sum += consumption_kwh
                cursor.cost_sum += cost_dollars
                cursor.last_start = start
                old = kept.get(start)
                if (
                    old is not None
                    and abs(old[2] - cursor.consumption_sum) < 1e-6
                    and abs(old[3] - cursor.cost_sum) < 1e-6
                ):
                    continue  # an existing row that needs nothing at all
                consumption_stats.append(
                    StatisticData(
                        start=start, state=consumption_kwh, sum=cursor.consumption_sum
                    )
                )
                cost_stats.append(
                    StatisticData(start=start, state=cost_dollars, sum=cursor.cost_sum)
                )

        if consumption_stats:
            consumption_metadata, cost_metadata = self._statistic_metadata()
            async_add_external_statistics(self.hass, consumption_metadata, consumption_stats)
            async_add_external_statistics(self.hass, cost_metadata, cost_stats)
            cursor.written += len(consumption_stats)
        return rest

    def _carry_existing_sums(self, day: date, cursor: _ImportCursor) -> None:
        """Continue the running sums from this series' last existing row in `day`."""
        kept = [
            (start, row)
            for start, row in cursor.existing.items()
            if local_day(start, self.timezone) == day
        ]
        if kept:
            row = max(kept)[1]
            cursor.consumption_sum, cursor.cost_sum = row[2], row[3]

    @staticmethod
    def _accumulate(
        points: list[tuple[datetime, float, float]], cursor: _ImportCursor
    ) -> tuple[list[StatisticData], list[StatisticData]]:
        """Turn (start, kWh, dollars) points into statistics rows.

        Advances the cursor's running sums, which is why points must arrive
        in chronological order.
        """
        consumption_stats: list[StatisticData] = []
        cost_stats: list[StatisticData] = []
        for start, consumption_kwh, cost_dollars in points:
            # Skips both the boundary point shared with the previous window
            # and anything already imported.
            if cursor.last_start is not None and start <= cursor.last_start:
                continue
            cursor.consumption_sum += consumption_kwh
            cursor.cost_sum += cost_dollars
            cursor.last_start = start
            consumption_stats.append(
                StatisticData(start=start, state=consumption_kwh, sum=cursor.consumption_sum)
            )
            cost_stats.append(
                StatisticData(start=start, state=cost_dollars, sum=cursor.cost_sum)
            )
        return consumption_stats, cost_stats


def _scale(table: dict[str, float], unit: str | None, default: str, label: str) -> float:
    """Look up a unit conversion, refusing to guess at an unknown one."""
    resolved = unit or default
    if resolved not in table:
        raise UpdateFailed(f"Unexpected {label} unit from Origin Energy: {unit}")
    return table[resolved]
