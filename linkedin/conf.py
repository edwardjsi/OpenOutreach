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
# One daemon process stops this many hours after `run_daemon` starts.
# Daily order: Catch Up batch first (scan + sends), then the 30-connect
# batch, then follow-ups with whatever time remains.
# Set to None to run until interrupted.
# ----------------------------------------------------------------------
DAEMON_MAX_RUNTIME_HOURS = 4.2

# ----------------------------------------------------------------------
# Campaign config (timing + ML defaults — hardcoded, no YAML)
# ----------------------------------------------------------------------
# The daily connect window opens when the Catch Up batch finishes (or at
# daemon start on a day with no Catch Up cards). The daemon spreads
# `connect_daily_limit` across CONNECT_WINDOW_HOURS, jitters each gap, then
# opens the next batch at the same anchor time tomorrow. A restart after the
# window closed re-anchors; the ActionLog daily cap still bounds the batch.
# 2.5h for 30 connects leaves a 5-minute gap per invite, which is what one
# scrape + LLM qualification + send actually costs.
CONNECT_WINDOW_HOURS = 2.5
CONNECT_WINDOW_JITTER = 0.15
CONNECT_WINDOW_MIN_INTERVAL_SECONDS = 60

# A browser failure during a connect attempt (stale selector, unexpected
# modal) must never turn into a visit loop. The lead is parked for the rest
# of the day (`find_ready_candidate` skips it) and the connect pump is
# paused, so a broken UI cannot re-visit the same profile.
CONNECT_UI_FAILURE_COOLDOWN_MINUTES = 360
CONNECT_UI_FAILURE_PAUSE_SECONDS = 900
# Consecutive browser failures across candidates before connects stop for
# the day. Two mean the flow itself changed, not that one profile is odd.
CONNECT_UI_FAILURE_LIMIT = 2

# The dedicated message hour for batched sequence campaigns (Campaign.
# send_window = message_hour). Starts MESSAGE_WINDOW_START_HOURS after the
# connect-window anchor — i.e. right after the connect batch — and runs for
# MESSAGE_WINDOW_HOURS.
MESSAGE_WINDOW_START_HOURS = 3
MESSAGE_WINDOW_HOURS = 1
MESSAGE_MIN_INTERVAL_SECONDS = 60

# LinkedIn People search is filtered to one country. Without this the
# LLM spends qualification calls rejecting profiles in the US, UK, and EU.
# 102713980 is LinkedIn's geo URN for India.
SEARCH_GEO_URN = "102713980"

# ----------------------------------------------------------------------
# Catch Up automation
# The daily scan runs first, at daemon start, and the whole send batch always
# finishes before the first connect. The connect window is re-anchored to the
# end of the batch so the full daily connect quota still fits.
# ----------------------------------------------------------------------
CATCHUP_ENABLED = True
CATCHUP_SCAN_DELAY_SECONDS = 600          # fallback slot when no scan is due at start
CATCHUP_SEND_MIN_INTERVAL_SECONDS = 60    # floor when spreading a batch
CATCHUP_SEND_MAX_INTERVAL_SECONDS = 180   # cap so the batch cannot run for hours
CATCHUP_BATCH_MAX_SECONDS = 2700          # whole batch target: 45 minutes
CATCHUP_MAX_ATTEMPTS = 3
CATCHUP_EVENT_DEDUPE_DAYS = 30            # suppress a lingering card for the same event
CATCHUP_PREFLIGHT_DELAY_SECONDS = 120     # connect start offset while the scan runs

# ----------------------------------------------------------------------
# Finance opt-out
# A lead who explicitly says they do not want to discuss personal finance is
# never messaged again. Detection runs on inbound messages; the flag lives on
# Lead. In this deployment every campaign is finance outreach.
# ----------------------------------------------------------------------
FINANCE_OPTOUT_GUARD_ENABLED = True

CAMPAIGN_CONFIG = {
    "check_pending_recheck_after_hours": 24,
    "qualification_n_mc_samples": 100,
    "min_ready_to_connect_prob": 0.6,
    "connect_supply_target": 30,
    "min_positive_pool_prob": 0.20,
    "embedding_model": "BAAI/bge-small-en-v1.5",
    "connect_no_candidate_delay_seconds": 60,
    "follow_up_connect_phase_recheck_seconds": 600,
    "search_every_n_labels": 10,
    "enrich_min_delay_seconds": 6,
    "enrich_max_delay_seconds": 10,
    "enrich_max_per_page": 10,
    "burst_min_seconds": 2700,   # 45 min
    "burst_max_seconds": 3900,   # 65 min
    "break_min_seconds": 600,    # 10 min
    "break_max_seconds": 1200,   # 20 min
}
