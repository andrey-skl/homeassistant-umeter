"""Constants for the umeter.nl integration."""

from __future__ import annotations

from datetime import timedelta

DOMAIN = "umeter"
NAME = "umeter.nl"
MANUFACTURER = "umeter.nl"
CONFIGURATION_URL = "https://app.umeter.nl"

PLATFORMS: list[str] = ["sensor"]

# Endpoints of the undocumented umeter.nl web API.
AUTH_URL = "https://auth.umeter.nl/token"
API_BASE_URL = "https://app.umeter.nl"
METERING_POINT_BASE_URL = "https://mp.umeter.nl"

# umeter.nl refreshes meter data at most a few times per day (the underlying
# values are requested from the Dutch grid operator once per day), so polling
# more often than once per hour gains nothing. One hour is the default; the
# options flow allows 15..1440 minutes.
DEFAULT_SCAN_INTERVAL = 60  # minutes
MIN_SCAN_INTERVAL = 15
MAX_SCAN_INTERVAL = 1440

# Number of days requested from /api/P4. Eight days keeps the response at
# daily granularity (>= 5 days => one value per day), which is all we need to
# compute a cumulative meter reading and limits the payload size.
LOOKBACK_DAYS = 8

# Timeout for a single HTTP request, in seconds.
REQUEST_TIMEOUT = 30

# Storage key/version for the persisted monotonic meter totals.
STORAGE_VERSION = 1
STORAGE_KEY_PREFIX = f"{DOMAIN}.totals"

# Config entry keys (credentials live in the entry; they are only read at runtime).
CONF_SCAN_INTERVAL = "scan_interval"
CONF_EAN = "ean"
CONF_ACCOUNT_ID = "account_id"
