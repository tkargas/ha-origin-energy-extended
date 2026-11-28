"""The United Energy (myEnergy) session an Origin Energy entry can fall back on.

Signing in to myEnergy needs a code sent by email or SMS every time, so the
password is never stored: the sign-in happens once from the Configure dialog,
and the session it creates is kept alive here with a request every 45
minutes. If the session ends anyway (Home Assistant was off for hours, the
portal logged it out), a repair notice asks for a new sign-in and Origin keeps
importing on its own meanwhile.
"""
from __future__ import annotations

import logging
import random
from collections.abc import Callable, Iterable
from datetime import date, datetime, timedelta, tzinfo
from typing import Any

import aiohttp
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import DOMAIN
from .ue_fill import describe_missing, import_hours, market_days
from .united_energy.api import MyEnergyApi
from .united_energy.aura import MyEnergyAuraClient
from .united_energy.auth import SignedIn
from .united_energy.const import KEEPALIVE_INTERVAL, KEEPALIVE_RETRY
from .united_energy.exceptions import MyEnergyApiError, MyEnergyAuthError, MyEnergyError
from .united_energy.portal import AuraContext
from .united_energy.tls import async_create_session

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 1


class UnitedEnergyLink:
    """One entry's United Energy session."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        self.hass = hass
        self._entry_id = entry.entry_id
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.united_energy.{entry.entry_id}"
        )
        self._data: dict[str, Any] = {}
        self._session: aiohttp.ClientSession | None = None
        self._api: MyEnergyApi | None = None
        self._dead = False
        self._stopped = False
        self._cancel_keepalive: Callable[[], None] | None = None
        self._last_contact: datetime | None = None

    # ------------------------------------------------------------------
    # State
    # ------------------------------------------------------------------

    @property
    def nmi(self) -> str | None:
        return self._data.get("nmi")

    @property
    def signed_in(self) -> bool:
        """A session has been set up (it may since have ended)."""
        return bool(self._data.get("cookies")) and bool(self.nmi)

    @property
    def usable(self) -> bool:
        """A session that is believed to still work."""
        return self.signed_in and not self._dead and not self._stopped

    async def async_load(self) -> None:
        """Read what was stored and resume the kept session, if any."""
        self._data = await self._store.async_load() or {}
        if self.signed_in:
            await self._async_open_client()
            self._start_keepalive()

    async def _async_save(self) -> None:
        await self._store.async_save(self._data)

    # ------------------------------------------------------------------
    # Signing in and out
    # ------------------------------------------------------------------

    async def async_adopt(
        self, signed_in: SignedIn, session: aiohttp.ClientSession, nmi: str, company: str
    ) -> None:
        """Take over a session the Configure dialog just signed in."""
        await self._async_close_session()
        self._data.update(
            cookies=signed_in.cookies,
            context=signed_in.context.as_dict(),
            nmi=nmi,
            company=company,
            signed_in_at=dt_util.utcnow().isoformat(),
        )
        self._session = session
        self._api = MyEnergyApi(
            MyEnergyAuraClient(
                session, signed_in.cookies, signed_in.context, self._async_session_changed
            )
        )
        self._dead = False
        self._last_contact = dt_util.utcnow()
        await self._async_save()
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)
        self._stop_keepalive()
        self._start_keepalive()

    async def async_sign_out(self) -> None:
        """Forget the session. Data already written is not touched."""
        self._stop_keepalive()
        await self._async_close_session()
        for key in ("cookies", "context", "nmi", "company", "signed_in_at"):
            self._data.pop(key, None)
        self._dead = False
        await self._async_save()
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    async def async_close(self) -> None:
        """Entry unload: stop pinging and let go of the session."""
        self._stopped = True
        self._stop_keepalive()
        await self._async_close_session()

    async def async_remove(self) -> None:
        """Entry removed: delete the stored session too."""
        await self.async_close()
        await self._store.async_remove()
        ir.async_delete_issue(self.hass, DOMAIN, self._issue_id)

    async def _async_open_client(self) -> None:
        self._session = await async_create_session(self.hass)
        self._api = MyEnergyApi(
            MyEnergyAuraClient(
                self._session,
                self._data.get("cookies") or {},
                AuraContext.from_dict(self._data.get("context")),
                self._async_session_changed,
            )
        )

    async def _async_close_session(self) -> None:
        if self._session is not None:
            await self._session.close()
        self._session = None
        self._api = None

    async def _async_session_changed(
        self, context: AuraContext | None, cookies: dict[str, str]
    ) -> None:
        """Keep the newest cookies and Aura context so a restart can resume."""
        if self._stopped or not self.signed_in:
            return
        self._data["cookies"] = cookies
        self._data["context"] = context.as_dict() if context else None
        await self._async_save()

    @property
    def _issue_id(self) -> str:
        return f"united_energy_signed_out_{self._entry_id}"

    @callback
    def _mark_dead(self) -> None:
        if self._dead:
            return
        _LOGGER.warning(
            "The United Energy (myEnergy) session has ended; Origin Energy will "
            "import from Origin only until you sign in again from Configure"
        )
        self._dead = True
        self._stop_keepalive()
        ir.async_create_issue(
            self.hass,
            DOMAIN,
            self._issue_id,
            is_fixable=False,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="united_energy_signed_out",
        )

    # ------------------------------------------------------------------
    # Data
    # ------------------------------------------------------------------

    async def _async_channels(
        self, first: date, last: date
    ) -> tuple[dict[str, Any], date | None]:
        """Meter data covering market days first..last, and where the portal says data ends.

        Asks for one day more than needed: the portal has been seen to
        return nothing for the last day asked for (27 Nov came back empty
        for a 26-27 Nov request although the portal showed it), so the end
        date may not be inclusive. If the portal refuses the extra day (not
        available yet), the exact range is asked for instead.
        """
        assert self._api is not None
        nmi = self.nmi
        account = await self._api.async_account_info(nmi)
        company = account.company or self._data.get("company") or ""
        self._data["company"] = company
        try:
            channels = await self._api.async_meter_data(
                nmi, company, first, last + timedelta(days=1)
            )
        except MyEnergyApiError as err:
            _LOGGER.debug("United Energy refused one extra day (%s); asking for %s to %s", err, first, last)
            channels = await self._api.async_meter_data(nmi, company, first, last)
        self._last_contact = dt_util.utcnow()
        return channels, account.end

    async def async_hours_for_days(
        self, days: Iterable[date], tz: tzinfo
    ) -> dict[date, list[tuple[datetime, float]]]:
        """United Energy's hours for each of these local days it has in full.

        Never raises: United Energy is only a fallback, so a failure here
        must not stop Origin's own data being imported. Days not returned
        are simply tried again on a later poll.
        """
        days = sorted(set(days))
        if not days or not self.usable or self._api is None:
            return {}
        span = market_days(days, tz)
        if span is None:
            return {}
        try:
            channels, _ = await self._async_channels(span[0], span[1])
        except MyEnergyAuthError:
            self._mark_dead()
            return {}
        except MyEnergyError as err:
            _LOGGER.warning("Could not read United Energy data, will retry: %s", err)
            return {}

        found: dict[date, list[tuple[datetime, float]]] = {}
        for day in days:
            hours = import_hours(channels, day, tz)
            if hours is not None:
                found[day] = hours
            else:
                _LOGGER.debug("United Energy does not have all of %s yet", day)
        return found

    async def async_fetch_day(
        self, day: date, tz: tzinfo
    ) -> list[tuple[datetime, float]] | None:
        """United Energy's hours for one local day; None if it lacks any of it.

        For the Manual-mode import button: failures are raised with a reason
        the button can show, rather than left for a later poll.
        """
        if not self.usable or self._api is None:
            raise HomeAssistantError("Not signed in to United Energy")
        span = market_days([day], tz)
        assert span is not None
        try:
            channels, available_to = await self._async_channels(span[0], span[1])
        except MyEnergyAuthError as err:
            self._mark_dead()
            raise HomeAssistantError(
                "The United Energy session has ended. Sign in again from "
                "Origin Energy > Configure > Sign in to United Energy"
            ) from err
        except MyEnergyError as err:
            raise HomeAssistantError(f"Could not read United Energy data: {err}") from err
        hours = import_hours(channels, day, tz)
        if hours is None:
            reason = describe_missing(channels, day, tz)
            if available_to is not None:
                reason += f"; the portal says data is available to {available_to}"
            _LOGGER.warning(
                "United Energy data for %s (asked for %s to %s) is incomplete: %s",
                day, span[0], span[1], reason,
            )
            raise HomeAssistantError(
                f"United Energy does not have all of {day}: {reason}. Nothing was changed"
            )
        return hours

    # ------------------------------------------------------------------
    # Keep-alive
    # ------------------------------------------------------------------

    @callback
    def _start_keepalive(self, delay: timedelta | None = None) -> None:
        if self._cancel_keepalive is not None or not self.usable:
            return
        if delay is None:
            # A little jitter keeps the request pattern from looking robotic.
            seconds = KEEPALIVE_INTERVAL.total_seconds() * random.uniform(0.85, 1.0)
        else:
            seconds = max(delay.total_seconds(), 1)
        self._cancel_keepalive = async_call_later(self.hass, seconds, self._async_keepalive)

    @callback
    def _stop_keepalive(self) -> None:
        if self._cancel_keepalive is not None:
            self._cancel_keepalive()
            self._cancel_keepalive = None

    async def _async_keepalive(self, _now: datetime) -> None:
        self._cancel_keepalive = None
        if not self.usable or self._api is None:
            return
        delay: timedelta | None = None
        try:
            idle = dt_util.utcnow() - (self._last_contact or dt_util.utcnow())
            if self._last_contact is not None and idle < KEEPALIVE_INTERVAL * 0.8:
                # A data request just did this job.
                delay = KEEPALIVE_INTERVAL - idle
                return
            try:
                await self._api.async_account_info(self.nmi)
            except MyEnergyAuthError:
                self._mark_dead()
                return
            except MyEnergyError as err:
                _LOGGER.debug("United Energy keep-alive failed, retrying soon: %s", err)
                delay = KEEPALIVE_RETRY
                return
            self._last_contact = dt_util.utcnow()
        except Exception:  # noqa: BLE001 - never let the loop die silently
            _LOGGER.exception("United Energy keep-alive failed unexpectedly")
            delay = KEEPALIVE_RETRY
        finally:
            self._start_keepalive(delay)
