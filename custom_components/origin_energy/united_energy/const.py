"""Constants for reading United Energy's myEnergy portal.

United Energy's customer portal (myenergy.ue.com.au) is the same Salesforce
Experience Cloud site that CitiPower and Powercor run, so the protocol is the
one documented by ha-citipower-myenergy (see __init__.py for credits).
"""

from __future__ import annotations

from datetime import timedelta, timezone

# --- Portal -------------------------------------------------------------------

BASE_URL = "https://myenergy.ue.com.au"
COMMUNITY_PATH = "/s"
AURA_ENDPOINT = f"{BASE_URL}{COMMUNITY_PATH}/sfsites/aura"
LOGIN_PAGE = f"{BASE_URL}{COMMUNITY_PATH}/login/"
HOME_PAGE = f"{BASE_URL}{COMMUNITY_PATH}/"
USAGE_PAGE = f"{BASE_URL}{COMMUNITY_PATH}/energy-usage"
REMOTING_ENDPOINT = f"{BASE_URL}/apexremote"
SESSION_TIME_URL = f"{BASE_URL}/_nc_external/system/security/session/SessionTimeServlet"

AURA_APP = "siteforce:communityApp"
LOGIN_AURA_APP = "siteforce:loginApp2"

# The portal's login form appends the network's brand to the email address
# before posting it. CitiPower/Powercor use ".VPN"; United Energy's brand on
# the shared portal is "UE". Not yet confirmed against a live United Energy
# sign-in: an email that already ends in one of KNOWN_SUFFIXES is sent as
# typed, so the suffix can be overridden from the sign-in form.
USERNAME_SUFFIX = ".UE"
KNOWN_SUFFIXES = (".UE", ".VPN")

# --- Apex methods -------------------------------------------------------------

APEX_LOGIN_CLASS = "LightningLoginFormController"
APEX_LOGIN_METHOD = "communityLogin"

APEX_USAGE_PAGE_CLASS = "EnergyUsageDetailPageController"
APEX_NMI_LIST_METHOD = "getEnergyUsageDetailWrapper"

APEX_ENERGY_INFO_CLASS = "EnergyInformationController"
APEX_ACCOUNT_INFO_METHOD = "retrieveAccountHolderInfo"
APEX_METER_DATA_METHOD = "getMeterData"

METER_DATA_FORMAT = "Customer Access NEM12"

MFA_CONTROLLER = "MFAEnablerController"
MFA_INITIATE = "initiateMFA"
MFA_VERIFY = "verifyMFA"
MFA_METHOD_EMAIL = "email"
MFA_METHOD_SMS = "sms"
MFA_CODE_LENGTH = 6

# --- Data ---------------------------------------------------------------------

# NEM12 interval data is recorded in market time: AEST all year, no daylight
# saving.
MARKET_TZ = timezone(timedelta(hours=10), "AEST")

# The portal itself requests at most ~3 months per call.
MAX_CHUNK_DAYS = 90

# --- Session ------------------------------------------------------------------

# The portal's session lasts about two hours idle, and Salesforce only extends
# it on a request in the second half of its life, so a ping every 45 minutes
# keeps it alive. Every new sign-in needs a code sent by email or SMS, which is
# why the session is kept rather than signing in again.
KEEPALIVE_INTERVAL = timedelta(minutes=45)
KEEPALIVE_RETRY = timedelta(minutes=2)

# Cookies not worth persisting: analytics identifiers, and the CSRF token
# cookie, which is re-read from each page load.
IGNORED_COOKIE_PREFIXES = ("_ga", "_gcl", "_fbp", "__Host-ERIC")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"
)
BROWSER_HEADERS = {
    "User-Agent": USER_AGENT,
    "Accept-Language": "en-AU,en;q=0.9",
    "sec-ch-ua": '"Chromium";v="140", "Not=A?Brand";v="24", "Google Chrome";v="140"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"Windows"',
}
