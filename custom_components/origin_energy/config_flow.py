"""Config flow for Origin Energy.

Asks for an imported browser session cookie rather than a password:
Origin's password endpoint is behind Kasada bot defence and cannot be
scripted. See docs/session-cookie.md.
"""
from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import voluptuous as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.selector import (
    BooleanSelector,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    OriginEnergyApiClient,
    OriginEnergyApiError,
    pick_service,
    pick_time_unit,
)
from .auth import (
    OriginEnergyAuthError,
    OriginEnergyBlocked,
    async_login_with_cookie,
    current_session_cookie,
)
from .const import (
    AUTH_DOMAIN,
    CONF_AGREEMENT_ID,
    CONF_IMPORT_MODE,
    CONF_MANUAL_STATISTIC_ID,
    CONF_RESET_STATISTICS,
    CONF_SESSION_COOKIE,
    CONF_TIME_UNIT,
    CONF_TIMEZONE,
    CONF_UPDATE_INTERVAL_HOURS,
    DEFAULT_TIMEZONE,
    DEFAULT_UPDATE_INTERVAL_HOURS,
    DOMAIN,
    IMPORT_MODE_AUTO,
    IMPORT_MODE_MANUAL,
    MAX_UPDATE_INTERVAL_HOURS,
    MIN_UPDATE_INTERVAL_HOURS,
)
from .manual_days import parse_statistic_id
from .united_energy.api import MyEnergyApi
from .united_energy.aura import MyEnergyAuraClient
from .united_energy.auth import MyEnergyLogin, SignedIn
from .united_energy.const import MFA_CODE_LENGTH, MFA_METHOD_EMAIL, MFA_METHOD_SMS
from .united_energy.exceptions import (
    MyEnergyCannotConnect,
    MyEnergyError,
    MyEnergyInvalidAuth,
    MyEnergyInvalidCode,
)
from .united_energy.models import NmiInfo
from .united_energy.tls import async_create_session as async_create_ue_session
from .united_energy_link import UnitedEnergyLink

_LOGGER = logging.getLogger(__name__)

STEP_USER_PLACEHOLDERS = {
    "jwks_url": f"https://{AUTH_DOMAIN}/.well-known/jwks.json",
    "cookie_origin": f"https://{AUTH_DOMAIN}",
}

# Fields of the United Energy sign-in steps (not stored).
CONF_UE_METHOD = "method"
CONF_UE_CODE = "code"
CONF_UE_RESEND = "resend"
CONF_UE_NMI = "nmi"

STEP_USER_DATA_SCHEMA = vol.Schema({vol.Required(CONF_SESSION_COOKIE): str})


class OriginEnergyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Origin Energy."""

    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OriginEnergyOptionsFlow:
        """Expose the Configure dialog on the integration entry."""
        return OriginEnergyOptionsFlow()

    def _configured_agreement_id(self) -> str | None:
        """Pin re-auth to the agreement this entry already tracks.

        Otherwise re-authenticating could silently move an entry onto a
        different meter, orphaning its statistics history.
        """
        if self.source != SOURCE_REAUTH:
            return None
        return self._get_reauth_entry().data.get(CONF_AGREEMENT_ID)

    async def _async_validate(
        self, cookie: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Exchange the cookie for tokens and read back the live service.

        Returns (entry_data, error_key) -- exactly one of which is set.
        """
        # A private session, because validating seeds a cookie into the jar
        # that must not leak into other integrations' requests.
        #
        # auto_cleanup=False + detach(): there is no config entry yet, so
        # automatic cleanup would only fire at Home Assistant shutdown and
        # the session would linger until then. Closing it instead is what
        # Home Assistant warns about -- detach() is the sanctioned way to
        # let go of one of its sessions.
        #
        # See coordinator.py: session default headers don't survive Home
        # Assistant, so the browser identity is applied per request.
        session = async_create_clientsession(self.hass, auto_cleanup=False)
        try:
            tokens = await async_login_with_cookie(session, cookie)
            services = await OriginEnergyApiClient(
                session, tokens.access_token
            ).async_get_services("ELECTRICITY")

            # An account can list a closed agreement alongside the live one,
            # so services[0] is whichever the gateway happened to return
            # first rather than the one still supplying power.
            service = pick_service(services, self._configured_agreement_id())
            if service is None:
                return None, "no_services"
            timezone = (
                ((service.get("property") or {}).get("address") or {}).get(
                    "components", {}
                ).get("timezone")
                or DEFAULT_TIMEZONE
            )
            time_unit = pick_time_unit(service.get("availableUsageTimeUnits"))
            _LOGGER.debug("Origin Energy usage granularity: %s", time_unit)

            return {
                # Persist the cookie Auth0 handed back, not the one pasted in
                # -- it may already have been rolled forward.
                CONF_SESSION_COOKIE: current_session_cookie(session) or cookie,
                CONF_AGREEMENT_ID: service["agreementId"],
                CONF_TIMEZONE: timezone,
                CONF_TIME_UNIT: time_unit,
                "nmi": (service.get("meterPoint") or {}).get("identifier"),
            }, None
        except OriginEnergyBlocked:
            # The cookie may be perfectly good; telling the user to copy it
            # again would send them chasing the wrong thing.
            return None, "blocked"
        except OriginEnergyAuthError:
            return None, "invalid_auth"
        except OriginEnergyApiError:
            return None, "cannot_connect"
        except Exception:  # noqa: BLE001
            _LOGGER.exception("Unexpected error setting up Origin Energy")
            return None, "unknown"
        finally:
            session.detach()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            data, error = await self._async_validate(
                user_input[CONF_SESSION_COOKIE].strip()
            )
            if error:
                errors["base"] = error
            else:
                assert data is not None
                await self.async_set_unique_id(data[CONF_AGREEMENT_ID])
                self._abort_if_unique_id_configured()
                nmi = data.pop("nmi", None)
                return self.async_create_entry(
                    title=f"Origin Energy ({nmi})" if nmi else "Origin Energy",
                    data=data,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
            description_placeholders=STEP_USER_PLACEHOLDERS,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Triggered when the stored session cookie stops working."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            data, error = await self._async_validate(
                user_input[CONF_SESSION_COOKIE].strip()
            )
            if error:
                errors["base"] = error
            else:
                assert data is not None
                data.pop("nmi", None)
                # Signing in as a different customer would otherwise rewrite
                # this entry's agreement id, silently pointing years of
                # statistics at someone else's meter.
                await self.async_set_unique_id(data[CONF_AGREEMENT_ID])
                self._abort_if_unique_id_mismatch(reason="wrong_account")
                # Keep the existing unique_id/entry so statistics history and
                # the Energy dashboard wiring survive the re-auth.
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(), data_updates=data
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )


class OriginEnergyOptionsFlow(OptionsFlow):
    """Let the poll interval be changed without editing the source.

    Origin publishes each day's usage in one batch at a time that moves
    around by hours (see DEFAULT_UPDATE_INTERVAL_HOURS), so the right
    interval depends on how promptly someone wants yesterday's data --
    which is a preference, not something the integration can derive.

    It also takes the id of a manual statistic: when set, Origin's data is
    not added for any day on which that statistic has data (see manual_days.py).
    """

    def __init__(self) -> None:
        self._login: MyEnergyLogin | None = None
        self._signed_in: SignedIn | None = None
        self._nmis: list[NmiInfo] = []
        self._error: str | None = None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose between the import settings and the United Energy sign-in."""
        # Labels given here as well as in the translations: a dict's values
        # are shown as-is, so the menu is readable even when Home Assistant
        # is still serving an older copy of this integration's text.
        menu = {
            "settings": "Import settings (Auto/Manual, update interval, manual statistic)",
            "ue_sign_in": "Sign in to United Energy",
        }
        link = self._link()
        if link is not None and link.signed_in:
            menu["ue_sign_out"] = "Sign out of United Energy"
        return self.async_show_menu(step_id="init", menu_options=menu)

    async def async_step_settings(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        current_manual = self.config_entry.options.get(CONF_MANUAL_STATISTIC_ID)

        if user_input is not None:
            current_manual = user_input.get(CONF_MANUAL_STATISTIC_ID)
            manual_id = None
            try:
                manual_id = parse_statistic_id(current_manual)
            except ValueError:
                errors[CONF_MANUAL_STATISTIC_ID] = "invalid_statistic_id"
            if not errors:
                reset = bool(user_input.get(CONF_RESET_STATISTICS))
                coordinator = getattr(self.config_entry, "runtime_data", None)
                if reset and not manual_id:
                    errors[CONF_RESET_STATISTICS] = "reset_needs_statistic"
                elif reset and coordinator is None:
                    errors[CONF_RESET_STATISTICS] = "reset_not_loaded"
            if not errors:
                data: dict[str, Any] = {
                    CONF_IMPORT_MODE: user_input.get(CONF_IMPORT_MODE, IMPORT_MODE_AUTO),
                    # The number selector hands back a float; storing the
                    # int keeps the stored options readable and avoids
                    # 4.0 != 4 comparing unequal against the default.
                    CONF_UPDATE_INTERVAL_HOURS: int(
                        user_input[CONF_UPDATE_INTERVAL_HOURS]
                    )
                }
                # Left out entirely when blank: the options are replaced
                # wholesale by this call, so omitting the key is how it is
                # cleared.
                if manual_id:
                    data[CONF_MANUAL_STATISTIC_ID] = manual_id
                if reset:
                    # Saved first so the coordinator sees the new id, then
                    # the one-time clear runs. The tick-box itself is not
                    # stored, so it is off again next time.
                    self.hass.config_entries.async_update_entry(
                        self.config_entry, options=data
                    )
                    try:
                        await coordinator.async_reset_for_manual_statistic()
                    except ValueError:
                        errors[CONF_MANUAL_STATISTIC_ID] = "invalid_statistic_id"
                    except TimeoutError:
                        errors[CONF_RESET_STATISTICS] = "reset_timed_out"
                if not errors:
                    return self.async_create_entry(data=data)

        current = self.config_entry.options.get(
            CONF_UPDATE_INTERVAL_HOURS, DEFAULT_UPDATE_INTERVAL_HOURS
        )
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_IMPORT_MODE,
                        default=self.config_entry.options.get(
                            CONF_IMPORT_MODE, IMPORT_MODE_AUTO
                        ),
                    ): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=IMPORT_MODE_AUTO, label="Auto"),
                                SelectOptionDict(value=IMPORT_MODE_MANUAL, label="Manual"),
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    ),
                    vol.Required(
                        CONF_UPDATE_INTERVAL_HOURS, default=current
                    ): NumberSelector(
                        NumberSelectorConfig(
                            min=MIN_UPDATE_INTERVAL_HOURS,
                            max=MAX_UPDATE_INTERVAL_HOURS,
                            step=1,
                            mode=NumberSelectorMode.BOX,
                            unit_of_measurement="hours",
                        )
                    ),
                    vol.Optional(
                        CONF_MANUAL_STATISTIC_ID,
                        description={"suggested_value": current_manual},
                    ): TextSelector(),
                    vol.Optional(CONF_RESET_STATISTICS, default=False): BooleanSelector(),
                }
            ),
            errors=errors,
        )

    # ------------------------------------------------------------------
    # United Energy (myEnergy) sign-in: the fallback for days Origin has
    # no data for. Email and password, then a code by email or SMS, then
    # which meter (NMI). The password is used once and never stored.
    # ------------------------------------------------------------------

    def _link(self) -> UnitedEnergyLink | None:
        coordinator = getattr(self.config_entry, "runtime_data", None)
        return getattr(coordinator, "united_energy", None)

    def _keep_options(self) -> ConfigFlowResult:
        """Finish without changing the import settings."""
        return self.async_create_entry(data=dict(self.config_entry.options))

    async def _async_close_login(self) -> None:
        if self._login is not None:
            await self._login.session.close()
            self._login = None

    @callback
    def async_remove(self) -> None:
        """Close an unfinished sign-in's session when the dialog goes away."""
        if self._login is not None:
            self.hass.async_create_task(self._login.session.close())
            self._login = None

    async def async_step_ue_sign_in(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if self._error:
            errors["base"], self._error = self._error, None
        if self._link() is None:
            return self.async_abort(reason="reset_not_loaded")
        if user_input is not None:
            await self._async_close_login()
            self._login = MyEnergyLogin(await async_create_ue_session(self.hass))
            try:
                page = await self._login.async_submit_credentials(
                    user_input[CONF_EMAIL], user_input[CONF_PASSWORD]
                )
            except MyEnergyInvalidAuth:
                errors["base"] = "ue_invalid_auth"
            except MyEnergyCannotConnect as err:
                _LOGGER.warning("Could not reach United Energy myEnergy: %s", err)
                errors["base"] = "ue_cannot_connect"
            except MyEnergyError as err:
                _LOGGER.warning("United Energy sign-in failed: %s", err)
                errors["base"] = "ue_unknown"
            else:
                if page is None:
                    # No verification step was asked for.
                    return await self._async_signed_in(await self._login.async_finish())
                if len(page.options) > 1:
                    return await self.async_step_ue_method()
                return await self._async_send_code(page.options[0])
            await self._async_close_login()

        return self.async_show_form(
            step_id="ue_sign_in",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="username")
                    ),
                    vol.Required(CONF_PASSWORD): TextSelector(
                        TextSelectorConfig(
                            type=TextSelectorType.PASSWORD, autocomplete="current-password"
                        )
                    ),
                }
            ),
            errors=errors,
        )

    async def async_step_ue_method(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._login is not None and self._login.mfa_page is not None
        if user_input is not None:
            return await self._async_send_code(user_input[CONF_UE_METHOD])
        page = self._login.mfa_page
        labels = {
            MFA_METHOD_SMS: f"SMS to {page.sms_hint}" if page.sms_hint else "SMS",
            MFA_METHOD_EMAIL: f"Email to {page.email_hint}" if page.email_hint else "Email",
        }
        return self.async_show_form(
            step_id="ue_method",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_UE_METHOD, default=page.options[0]): SelectSelector(
                        SelectSelectorConfig(
                            options=[
                                SelectOptionDict(value=m, label=labels[m]) for m in page.options
                            ],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def _async_send_code(self, method: str) -> ConfigFlowResult:
        assert self._login is not None
        try:
            await self._login.async_send_code(method)
        except MyEnergyError as err:
            _LOGGER.warning("United Energy could not send a code: %s", err)
            await self._async_close_login()
            self._error = "ue_send_failed"
            return await self.async_step_ue_sign_in()
        return await self.async_step_ue_code()

    async def async_step_ue_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        assert self._login is not None
        errors: dict[str, str] = {}
        if user_input is not None:
            if user_input.get(CONF_UE_RESEND):
                return await self._async_send_code(self._login.method)
            code = "".join(ch for ch in str(user_input.get(CONF_UE_CODE, "")) if ch.isdigit())
            if len(code) != MFA_CODE_LENGTH:
                errors[CONF_UE_CODE] = "ue_invalid_code"
            else:
                try:
                    signed_in = await self._login.async_verify_code(code)
                except MyEnergyInvalidCode:
                    errors[CONF_UE_CODE] = "ue_invalid_code"
                except MyEnergyCannotConnect as err:
                    _LOGGER.warning("Could not reach United Energy myEnergy: %s", err)
                    errors["base"] = "ue_cannot_connect"
                except MyEnergyError as err:
                    _LOGGER.warning("United Energy sign-in failed: %s", err)
                    errors["base"] = "ue_unknown"
                else:
                    return await self._async_signed_in(signed_in)

        return self.async_show_form(
            step_id="ue_code",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_UE_CODE, default=""): TextSelector(
                        TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="one-time-code")
                    ),
                    vol.Optional(CONF_UE_RESEND, default=False): BooleanSelector(),
                }
            ),
            errors=errors,
            description_placeholders={"method": self._login.method},
        )

    async def _async_signed_in(self, signed_in: SignedIn) -> ConfigFlowResult:
        """Pick the meter, or ask which one when the login sees several."""
        assert self._login is not None
        self._signed_in = signed_in
        api = MyEnergyApi(MyEnergyAuraClient(self._login.session, signed_in.cookies, signed_in.context))
        try:
            nmis = await api.async_list_nmis()
        except MyEnergyError as err:
            _LOGGER.warning("Could not list United Energy meters: %s", err)
            await self._async_close_login()
            return self.async_abort(reason="ue_no_meter")
        self._nmis = [n for n in nmis if n.active] or nmis
        if not self._nmis:
            await self._async_close_login()
            return self.async_abort(reason="ue_no_meter")
        if len(self._nmis) == 1:
            return await self._async_adopt(self._nmis[0].nmi)
        return await self.async_step_ue_nmi()

    async def async_step_ue_nmi(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return await self._async_adopt(user_input[CONF_UE_NMI])
        # The Origin entry's title carries its NMI; offer that meter first.
        title = self.config_entry.title or ""
        default = next(
            (n.nmi for n in self._nmis if n.nmi[:10] and n.nmi[:10] in title),
            self._nmis[0].nmi,
        )
        return self.async_show_form(
            step_id="ue_nmi",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_UE_NMI, default=default): SelectSelector(
                        SelectSelectorConfig(
                            options=[SelectOptionDict(value=n.nmi, label=n.label) for n in self._nmis],
                            mode=SelectSelectorMode.LIST,
                        )
                    )
                }
            ),
        )

    async def _async_adopt(self, nmi: str) -> ConfigFlowResult:
        """Hand the signed-in session over to the running integration."""
        assert self._login is not None and self._signed_in is not None
        link = self._link()
        if link is None:
            await self._async_close_login()
            return self.async_abort(reason="reset_not_loaded")
        api = MyEnergyApi(
            MyEnergyAuraClient(self._login.session, self._signed_in.cookies, self._signed_in.context)
        )
        try:
            company = (await api.async_account_info(nmi)).company
        except MyEnergyError as err:
            # Not fatal: it is looked up again on first use.
            _LOGGER.debug("Could not read the United Energy account details yet: %s", err)
            company = ""
        session = self._login.session
        self._login = None  # the link owns the session from here
        await link.async_adopt(self._signed_in, session, nmi, company)
        coordinator = self.config_entry.runtime_data
        self.hass.async_create_task(coordinator.async_request_refresh())
        return self._keep_options()

    async def async_step_ue_sign_out(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        link = self._link()
        if link is None:
            return self.async_abort(reason="reset_not_loaded")
        if user_input is not None:
            await link.async_sign_out()
            return self._keep_options()
        return self.async_show_form(step_id="ue_sign_out", data_schema=vol.Schema({}))
