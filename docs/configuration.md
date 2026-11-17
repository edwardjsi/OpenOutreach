# Configuration

Configuration is split between environment variables (`.env` file), Django models (managed via interactive
onboarding or Django Admin), and hardcoded defaults in `linkedin/conf.py`.

## LLM Configuration (`.env`)

LLM settings are stored in `.env` (project root). Any
OpenAI-compatible provider works. These are prompted during interactive onboarding if missing.

| Variable | Description | Default |
|:---------|:------------|:--------|
| `LLM_API_KEY` | API key for an OpenAI-compatible provider. | (required) |
| `AI_MODEL` | Model identifier for qualification, follow-up, and search keyword generation. | (required) |
| `LLM_API_BASE` | Base URL for the API endpoint. | (none) |

These can also be set as environment variables directly.

## Campaign Settings (Django Model)

Campaign data is stored in the `Campaign` Django model (with `name` and `users` M2M), managed via
Django Admin (`/admin/`) or created during interactive onboarding.

| Field | Type | Description |
|:------|:-----|:------------|
| `product_docs` | text | Product/service description. Used by LLM qualification, follow-up agent, and search keyword generation. |
| `campaign_objective` | text | Campaign goal. Used by LLM qualification, follow-up agent, and search keyword generation. |
| `booking_link` | string | URL included in follow-up messages when suggesting a meeting. |

## Account Settings (Django Model)

Account data is stored in the `LinkedInProfile` Django model (1:1 with `auth.User`), managed via
Django Admin or created during interactive onboarding.

| Field | Type | Description | Default |
|:------|:-----|:------------|:--------|
| `linkedin_username` | string | LinkedIn login email. | (required) |
| `linkedin_password` | string | LinkedIn password. | (required) |
| `active` | boolean | Enable/disable this account. | `true` |
| `subscribe_newsletter` | boolean | Receive OpenOutreach updates. | `true` |
| `connect_daily_limit` | integer | Max connection requests per day. | `25` |
| `connect_weekly_limit` | integer | Max connection requests per week. | `175` |
| `follow_up_daily_limit` | integer | Max follow-up messages per day. | `120` |
| `legal_accepted` | boolean | Whether the user accepted the legal notice. | `false` |

Rate limiting is enforced by `LinkedInProfile` methods (`can_execute()`, `record_action()`,
`mark_exhausted()`) backed by the `ActionLog` model, surviving daemon restarts.

`follow_up_daily_limit` is shared by every campaign. Give a busy discovery campaign its
own `Campaign.daily_message_limit` so sequence nudges keep headroom: with the default of
120, a discovery cap of 80 leaves 40 slots a day for Catch Up and follower steps. Without
it, a large discovery backlog can spend the whole budget and push a due nudge to the next
day.

See [connect_daily_limit.md](connect_daily_limit.md) for the current per-account
connect quota, its pacing across the daily window, and how to change it.

### GDPR Location Detection

On the first run, the daemon checks the logged-in user's LinkedIn country code against a static set of
ISO-2 codes for jurisdictions with opt-in email marketing laws (EU/EEA, UK, Switzerland, Canada, Brazil,
Australia, Japan, South Korea, New Zealand).

- **Non-GDPR location**: `subscribe_newsletter` is auto-set to `true` for that account.
- **GDPR-protected location**: the existing value is preserved (no override).
- **Unknown/empty location**: defaults to GDPR-protected (errs on the side of caution).

This check runs once per account (a database marker record prevents re-runs).

## Hardcoded Defaults (`conf.py:CAMPAIGN_CONFIG`)

Timing and ML defaults are hardcoded in `linkedin/conf.py`. These are not user-configurable.

| Key | Value | Description |
|:----|:------|:------------|
| `check_pending_recheck_after_hours` | `24` | Base interval (hours) before first pending check. Doubles per profile via exponential backoff. |
| `enrich_min_delay_seconds` | `6` | Min pause (seconds) between enrichment API calls during auto-discovery. |
| `enrich_max_delay_seconds` | `10` | Max pause (seconds) — actual delay is `random.uniform(min, max)`. |
| `enrich_max_per_page` | `10` | Max profiles enriched per discovered page (DOM order, LinkedIn relevance). |
| `burst_min_seconds` | `2700` | Min work burst (45 min) before the daemon takes a human-rhythm break. |
| `burst_max_seconds` | `3900` | Max work burst (65 min). Actual burst is `random.uniform(min, max)`. |
| `break_min_seconds` | `600` | Min break length (10 min) after each burst. |
| `break_max_seconds` | `1200` | Max break length (20 min). |
| `qualification_n_mc_samples` | `100` | Monte Carlo samples for BALD computation. |
| `min_ready_to_connect_prob` | `0.9` | GP probability threshold for promoting QUALIFIED to READY_TO_CONNECT. |
| `min_positive_pool_prob` | `0.20` | P(f > 0.5) threshold for positive pool check in exploit mode. |
| `embedding_model` | `BAAI/bge-small-en-v1.5` | FastEmbed model for 384-dim profile embeddings. |
| `connect_no_candidate_delay_seconds` | `300` | Delay when candidate pool is empty. |
| `check_pending_jitter_factor` | `0.2` | Multiplicative jitter factor for backoff. |

Connect pacing is controlled by module-level constants (not `CAMPAIGN_CONFIG`):
`CONNECT_WINDOW_HOURS` (2), `CONNECT_WINDOW_JITTER` (0.15), and
`CONNECT_WINDOW_MIN_INTERVAL_SECONDS` (60). The window is anchored once per
UTC day and stored in `LinkedInProfile.connect_window_anchor`; a daemon start
later that day reuses the stored anchor instead of opening a second batch.
`handle_connect` also reschedules when the window is closed. The daily quota
comes from `LinkedInProfile.connect_daily_limit`. The remaining quota is
spread evenly across the rest of the window, and the next batch opens at the
same anchor time the following day.

Daemon lifetime is controlled by `DAEMON_MAX_RUNTIME_HOURS` (4.2). It uses the
same start anchor as the connect window: once the budget is spent the loop
claims no new task and exits, and idle sleeps are clamped to the remaining
time. Set it to `None` to run until stopped. The schedule is:

- **0:00–2:00** — connects (`connect_daily_limit`, default 25, spread across
  `CONNECT_WINDOW_HOURS`).
- **2:00–3:00** — Catch Up: the scan fires at 2:10, then every captured draft
  is spread so the batch finishes before 3:00.
- **3:00–4:00** — batched sequence campaigns (`Campaign.send_window =
  message_hour`), e.g. the follower nudge campaign at its
  `daily_message_limit` (default 30).
- **4:00–4:12** — buffer for the last in-flight send.

Catch Up automation constants:

- `CATCHUP_ENABLED` (`True`) — master switch.
- `CATCHUP_SCAN_DELAY_SECONDS` (`600`) — delay after the connect window closes before the daily scan.
- `CATCHUP_SEND_MIN_INTERVAL_SECONDS` (`60`) — floor when the scan spreads its batch before 3:00.
- `CATCHUP_MAX_ATTEMPTS` (`3`) — send attempts before a draft is marked failed.

Message-hour constants:

- `MESSAGE_WINDOW_START_HOURS` (`3`) — hours after the connect-window anchor.
- `MESSAGE_WINDOW_HOURS` (`1`) — length of the dedicated message window.
- `MESSAGE_MIN_INTERVAL_SECONDS` (`60`) — floor when spreading a batch.

The scan runs at most once per UTC day (the same day boundary as the connect
quota). `scheduler.align_pending_catchup_scans()` leaves the pending scan
alone when one already completed today, so restarting the daemon does not
trigger a second pass.

Catch Up messages and the deterministic follow-up sequences live in `catchup_messages.md` at the project root.

Other constants: `MIN_DELAY` (5s) / `MAX_DELAY` (8s) for human-like wait timing.

See [Templating](./templating.md) for follow-up messaging configuration.