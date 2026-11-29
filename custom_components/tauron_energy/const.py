"""Constants for the Tauron Energy integration."""

from datetime import timedelta

DOMAIN = "tauron_energy"

CONF_METER_ID = "meter_id"

SERVICE_URL = "https://elicznik.tauron-dystrybucja.pl"
LOGIN_URL = "https://logowanie.tauron-dystrybucja.pl/login"
SELECT_METER_URL = f"{SERVICE_URL}/ustaw_punkt"
DATA_URL = f"{SERVICE_URL}/energia/do/dane"

TIME_ZONE = "Europe/Warsaw"

# Tauron publishes hourly data with a lag of roughly 8 hours, in batches.
# Polled once a day: Tauron blocks logins after too many attempts.
UPDATE_INTERVAL = timedelta(days=1)
# Days imported on the first run.
BACKFILL_DAYS = 30
# Days re-imported on every run, so late or corrected hours are picked up.
REFRESH_DAYS = 3

# Failure backoff: BACKOFF_BASE * 2**(failures-1), capped at BACKOFF_MAX.
BACKOFF_BASE = timedelta(minutes=5)
BACKOFF_MAX = timedelta(hours=6)
# Minimum wait after Tauron tells us we are rate limited.
RATE_LIMIT_MIN_BACKOFF = timedelta(hours=1)
# Random +/- fraction applied to every scheduled delay.
JITTER_RATIO = 0.1
# Entries start their first import spread over this window.
START_SPREAD = timedelta(minutes=10)
# Minimum gap between any two Tauron requests across all entries.
MIN_REQUEST_GAP = timedelta(seconds=30)
# A Repairs issue is raised when syncing has failed for this long.
OUTDATED_AFTER = timedelta(hours=3)
REQUEST_TIMEOUT = 60
