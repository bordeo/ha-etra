"""Constants for the ETRA integration."""

from __future__ import annotations

from zoneinfo import ZoneInfo

DOMAIN = "etra"

MANUFACTURER = "ETRA S.p.A."
ATTRIBUTION = "Data from the ETRA Sportello Online"

CONF_USERNAME = "username"
CONF_PASSWORD = "password"
CONF_SCAN_INTERVAL = "scan_interval"
CONF_INCLUDE_INACTIVE = "include_inactive"

DEFAULT_SCAN_INTERVAL_HOURS = 6
MIN_SCAN_INTERVAL_HOURS = 1
MAX_SCAN_INTERVAL_HOURS = 24

BASE_URL = "https://www.etraspa.it"
CLIENT_ID = "etra-web"
OIDC_SCOPE = "openid profile email"
# The value itself contains a literal %2F. The web app builds it with
# encodeURIComponent("/") and Keycloak compares that exact redirect URI.
REDIRECT_URI = f"{BASE_URL}/sportello-online/auth/gateway?returnTo=%2F"
AUTH_URL = f"{BASE_URL}/idp/realms/etra/protocol/openid-connect/auth"
TOKEN_URL = f"{BASE_URL}/idp/realms/etra/protocol/openid-connect/token"

SUPPLY_LIST_URL = f"{BASE_URL}/api/supply/web/v1/list"
METER_READ_URL = f"{BASE_URL}/api/supply/web/v1/meter-read/list"
METER_URL = f"{BASE_URL}/api/supply/web/v1/meter/list"
DISPOSAL_URL = f"{BASE_URL}/api/supply/web/v1/door-to-door-disposal/list"
CONTAINER_URL = f"{BASE_URL}/api/supply/web/v1/door-to-door-container/list"
SUMMARY_URL = f"{BASE_URL}/api/supply/web/v1/disposal-summary"
BILL_URL = f"{BASE_URL}/api/bill/web/v1/bill/list"

DISPOSAL_PAGE_SIZE = 25
MAX_DISPOSAL_PAGES = 100

USER_AGENT = "ha-etra/0.1.0 (+https://github.com/bordeo/ha-etra)"
ALLOWED_HOSTS = frozenset({"www.etraspa.it", "etraspa.it"})

ROME = ZoneInfo("Europe/Rome")

PAYMENT_STATUS_OPTIONS = ["paid", "unpaid", "surplus"]
