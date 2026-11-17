# linkedin/conf.py
from __future__ import annotations

from pathlib import Path

from linkedin.tz_detect import system_timezone


# ----------------------------------------------------------------------
# Paths
# ----------------------------------------------------------------------
ROOT_DIR = Path(__file__).parent.parent

PROMPTS_DIR = Path(__file__).parent / "templates" / "prompts"

DIAGNOSTICS_DIR = Path("/tmp/openoutreach-diagnostics")

FASTEMBED_CACHE_DIR = ROOT_DIR / ".cache" / "fastembed"

FIXTURE_DIR = ROOT_DIR / "tests" / "fixtures"
FIXTURE_PROFILES_DIR = FIXTURE_DIR / "profiles"
FIXTURE_PAGES_DIR = FIXTURE_DIR / "pages"
DUMP_PAGES = False

MIN_DELAY = 5
MAX_DELAY = 8

# ----------------------------------------------------------------------
# Browser config
# ----------------------------------------------------------------------
BROWSER_SLOW_MO = 200
BROWSER_DEFAULT_TIMEOUT_MS = 30_000
BROWSER_LOGIN_TIMEOUT_MS = 40_000
BROWSER_NAV_TIMEOUT_MS = 10_000
HUMAN_TYPE_MIN_DELAY_MS = 50
HUMAN_TYPE_MAX_DELAY_MS = 200

# ----------------------------------------------------------------------
# Onboarding defaults (shown to user during interactive setup)
# ----------------------------------------------------------------------
DEFAULT_CONNECT_DAILY_LIMIT = 25
DEFAULT_CONNECT_WEEKLY_LIMIT = 175
DEFAULT_FOLLOW_UP_DAILY_LIMIT = 120

# ----------------------------------------------------------------------
# Active-hours schedule (daemon pauses outside this window)
# Set to False to run 24/7.
# ----------------------------------------------------------------------
ENABLE_ACTIVE_HOURS = False
ACTIVE_START_HOUR = 9   # inclusive, local time
ACTIVE_END_HOUR = 19    # exclusive, local time
ACTIVE_TIMEZONE = system_timezone()
REST_DAYS = (5, 6)      # 0=Mon … 6=Sun; default Sat+Sun off

# ----------------------------------------------------------------------
# Daemon lifetime
# One daemon process stops this many hours after `run_daemon` starts
# (the same anchor as the connect window). Schedule:
#   0–2h connects, 2–3h Catch Up, 3–4h batched sequence campaigns,
#   then a 12-minute buffer for the last in-flight send.
# Set to None to run until interrupted.
# ----------------------------------------------------------------------
DAEMON_MAX_RUNTIME_HOURS = 4.2

# ----------------------------------------------------------------------
# Campaign config (timing + ML defaults — hardcoded, no YAML)
# ----------------------------------------------------------------------
# The daily connect batch is anchored to daemon start (`make up` /
# `manage.py rundaemon`). The daemon spreads `connect_daily_limit` across
# CONNECT_WINDOW_HOURS, jitters each gap, then opens the next batch at the
# same anchor time tomorrow.
CONNECT_WINDOW_HOURS = 2
CONNECT_WINDOW_JITTER = 0.15
CONNECT_WINDOW_MIN_INTERVAL_SECONDS = 60

# The dedicated message hour for batched sequence campaigns (Campaign.
# send_window = message_hour). Starts MESSAGE_WINDOW_START_HOURS after the
# connect-window anchor and runs for MESSAGE_WINDOW_HOURS.
MESSAGE_WINDOW_START_HOURS = 3
MESSAGE_WINDOW_HOURS = 1
MESSAGE_MIN_INTERVAL_SECONDS = 60

# ----------------------------------------------------------------------
# Catch Up automation
# Once a day, shortly after the connect window closes, the daemon scrapes
# LinkedIn's Catch Up page, sends the pre-filled messages, and runs the
# deterministic follow-up sequence from catchup_messages.md.
# ----------------------------------------------------------------------
CATCHUP_ENABLED = True
CATCHUP_SCAN_DELAY_SECONDS = 600          # 10 min after the connect window
CATCHUP_SEND_MIN_INTERVAL_SECONDS = 60    # floor when spreading a batch
CATCHUP_MAX_ATTEMPTS = 3

CAMPAIGN_CONFIG = {
    "check_pending_recheck_after_hours": 24,
    "qualification_n_mc_samples": 100,
    "min_ready_to_connect_prob": 0.9,
    "min_positive_pool_prob": 0.20,
    "embedding_model": "BAAI/bge-small-en-v1.5",
    "connect_no_candidate_delay_seconds": 300,
    "enrich_min_delay_seconds": 6,
    "enrich_max_delay_seconds": 10,
    "enrich_max_per_page": 10,
    "burst_min_seconds": 2700,   # 45 min
    "burst_max_seconds": 3900,   # 65 min
    "break_min_seconds": 600,    # 10 min
    "break_max_seconds": 1200,   # 20 min
}