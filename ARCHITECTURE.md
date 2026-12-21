# Architecture

Detailed module documentation for OpenOutreach. See `CLAUDE.md` for rules and quick reference.

## Entry Flow

`manage.py` — stock Django management entrypoint. Bare `python manage.py` (no args) defaults to `rundaemon`.

### `rundaemon` management command (`management/commands/rundaemon.py`)

Startup sequence:
1. **Configure logging** — DEBUG level, suppresses noisy third-party loggers (urllib3, httpx/httpx2, pydantic_ai, openai, playwright, etc.). `httpx2`/`httpcore2` are listed because recent `openai` SDKs ship on pydantic's `httpx2` fork instead of `httpx`.
2. **Ensure DB** — `migrate --no-input` + `setup_crm` (idempotent).
3. **Onboard** — checks `missing_keys()`; if incomplete: uses `--onboard <config.json>` (non-interactive), falls back to interactive wizard (TTY), or exits with clear error (no TTY).
4. **Validate** — `LLM_API_KEY`, active `LinkedInProfile`, at least one campaign.
5. **Session** — `get_or_create_session(profile)`, sets default campaign (first campaign).
6. **Newsletter** — GDPR override + `ensure_newsletter_subscription()` (marker-guarded, runs once).
7. **Run** — `run_daemon(session)`.

Docker `start` script handles only Xvfb/VNC setup, then `exec python manage.py rundaemon "$@"`.

### Other management commands

- `onboard` — standalone onboarding (interactive or `--non-interactive` with `--config-file` / individual flags).
- `setup_crm` — idempotent CRM bootstrap (default Site).
- `add_seeds` — add seed LinkedIn profile URLs to a campaign.
- `dedupe_leads` (`--handle`, `--dry-run`) — resolves missing Lead URNs by live scrape and merges any row whose scraped URN is already owned by another Lead (`linkedin/db/leads.py:merge_leads`), fixing duplicate rows created from slug aliases (e.g. a short Catch Up vanity URL vs the canonical discovery slug).
- `worklog` — writes `docs/<YYYY-MM-DD>-work-log.md` from git (commits, dirty tree, per-file churn) and `data/db.sqlite3` (ActionLog, Task, DraftedCatchUp, Deal, ChatMessage). Deterministic, no LLM. `--date` / `--tz` / `--print` / `--force` / `--tests`. Refuses to overwrite a hand-written log unless `--force`; re-runs overwrite its own output (marker line).

## Onboarding (`onboarding.py`)

`OnboardConfig` — pure dataclass with all onboarding fields. Two constructors:
- `OnboardConfig.from_json(path)` — from JSON file (cloud / non-interactive).
- `collect_from_wizard()` — interactive questionary wizard (needs TTY), only asks for `missing_keys()`.

Single write path: `apply(config)` — idempotent, creates missing Campaign, LinkedInProfile, env vars, and legal acceptance. Four components:

1. **Campaign** — name, product docs, objective, booking link, seed URLs. Creates `Campaign` with M2M user membership.
2. **LinkedInProfile** — email, password, newsletter, rate limits. Django username from email slug.
3. **LLM config** — `LLM_PROVIDER`, `LLM_API_KEY`, `AI_MODEL`, `LLM_API_BASE` → writes to `SiteConfig` singleton in DB.
4. **Legal notice** — per-account acceptance stored as `LinkedInProfile.legal_accepted`.

## Profile State Machine

`enums.py:ProfileState` (TextChoices) values ARE CRM stage names: QUALIFIED, READY_TO_CONNECT, READY_TO_MESSAGE, PENDING, CONNECTED, COMPLETED, FAILED. Pre-Deal states: url_only (Lead row exists but `embedding` is null), enriched (has `embedding`). `Lead.disqualified=True` = permanent account-level exclusion. LLM rejections = FAILED Deals with wrong_fit outcome (campaign-scoped). READY_TO_MESSAGE is the entry state for imported sequence-campaign recipients; it transitions to CONNECTED after the intro is sent.

`crm/models/deal.py:Outcome` (TextChoices): converted, not_interested, wrong_fit, no_budget, has_solution, bad_timing, unresponsive, unknown, opted_out, unfollowed. Used by `Deal.outcome`.

## Task Queue

Persistent queue backed by `Task` model. Worker loop in `daemon.py`: `seconds_until_active()` guard pauses outside active hours/rest days → pop oldest due task → set campaign on session → RUNNING → dispatch via `_HANDLERS` dict → COMPLETED/FAILED. Failures captured by `failure_diagnostics()` context manager.

The loop is bounded by `DAEMON_MAX_RUNTIME_HOURS` (4.2, `conf.py`). `RuntimeLimit` anchors a monotonic deadline at `run_daemon` start, refuses to claim a task after it expires, and clamps every idle sleep to the remaining budget — so the process exits within one in-flight task of the limit. The daily order is: Catch Up scan + send batch first, then the 30-connect batch, then follow-ups with the remaining time. `Task.priority` makes that order explicit in the queue (`catchup_scan` 50, `send_catchup` 40, `connect` 30, `check_pending` 20, `send_intro`/`follow_up` 10); `handle_follow_up` additionally re-queues itself while the connect quota is unspent and the window open. The Catch Up scan compresses its batch (60–180s spacing, 45-minute cap), aligns pending connects behind the batch, and re-anchors the connect window to the batch end (`reanchor_connect_window`), so the full quota still fits. The connect window anchor is persisted (`LinkedInProfile.connect_window_anchor`); a restart inside the window reuses it, a restart after it closed re-anchors to the restart time (the ActionLog daily cap still bounds the batch), and the catch-up scan is day-scoped so a restart never repeats it. Set `None` to run until interrupted. With the default Docker workflow (`local.yml`), `restart: on-failure` lets the clean exit stop the container.

Task creation is centralized in `linkedin/tasks/scheduler.py`. No other module inserts Task rows. The module exposes three layers: (1) low-level `enqueue_connect`/`enqueue_check_pending`/`enqueue_follow_up`/`enqueue_send_intro` with per-call dedup against existing PENDING rows, (2) a state-transition hook `on_deal_state_entered(deal)` fired by `set_profile_state()` that picks the right task for the new state, and (3) `reconcile(session)` which walks CRM state and recreates missing tasks.

The daemon calls `reconcile()` whenever the queue has no ready task — startup and every idle cycle. This is the retry mechanism: a handler that crashes mid-execution leaves a FAILED task with no successor, and the next idle cycle re-creates it from the Deal's state. `AuthenticationError` (401) triggers `session.reauthenticate()` then marks the task FAILED so reconcile picks it up. A failed login/session validation surfaces as `LoginFailedError` (raised by `browser/login.py` for both fresh logins and rejected saved cookies) and is fatal anywhere: the daemon marks the task FAILED and returns immediately (clean exit) from the task loop, Catch Up preflight, or `rundaemon` startup rather than hammering `/login/` in a loop, and handler-level catch-alls re-raise it. The same task error (exception type + message) recurring more than three times in a row also stops the daemon (`REPEATED_ERROR_LIMIT = 3`), after marking that task FAILED; the counter resets on a successful task or a different error. All fatal stops go through `daemon.stop_daemon()`, which logs the exception type/message/task and writes `data/daemon-stop.txt` (reason, error, task fields, traceback) so the failure can be diagnosed after the container stops.

Six task types (handlers in `linkedin/tasks/`, signature: `handle_*(task, session, qualifiers)`):

1. **`handle_connect`** — Uses the `ConnectStrategy` dataclass to pull a candidate via `find_candidate()` from `pools.py`. Unreachable detection after `MAX_CONNECT_ATTEMPTS` (3). A Playwright failure during the flow parks the lead (`Deal.connect_retry_after`, `CONNECT_UI_FAILURE_COOLDOWN_MINUTES`) and pushes the next connect task out by at least `CONNECT_UI_FAILURE_PAUSE_SECONDS`; `find_ready_candidate` skips parked deals, so a stale UI selector cannot re-visit the same profile in a loop. A second consecutive failure trips a circuit breaker (`CONNECT_UI_FAILURE_LIMIT`): connects are disabled until the next window, an ERROR is logged, and a page dump is saved under `/tmp/openoutreach-diagnostics`.
2. **`handle_check_pending`** — Per-profile. Exponential backoff with jitter. On acceptance → enqueues `follow_up`. A 403/404 (`ProfileInaccessibleError` — deleted, private, or renamed profile) marks the Deal FAILED with a reason instead of retrying forever.
3. **`handle_follow_up`** — Per-profile. Discovery campaigns call `run_follow_up_agent()` which returns a `FollowUpDecision` (structured output: `send_message`/`mark_completed`/`wait`). Sequence campaigns (`Campaign.kind == sequence`) delegate to `tasks/sequence.py`, which advances the campaign's markdown sequence deterministically; an inbound reply sets `profile_summary["seq_handoff_at"]` and every later turn goes to `run_follow_up_agent()` instead. `manage.py recover_threads` re-opens threads the old engine closed on a reply.
4. **`handle_catchup_scan`** — At most once per local day, at daemon start before the connect batch (a restart does not re-run a scan that already ran). Scrapes `/mynetwork/catch-up/`, reads each card's `Message` button `aria-label` (`Message <Name>: <suggested text>`) and the card's `/in/` link, classifies the event, stores drafts in `DraftedCatchUp`, and queues one send per card. The log prints the backlog and names. The send batch always owns the first slot (60–180s spacing, 45-minute cap): pending connects are aligned behind it and the connect window is re-anchored to the batch end, so catchups finish before the first connect. The scan captures every card with a profile URL; leads already in a Catch Up sequence, engaged in other campaigns, or finance opted-out still have their cards scanned. Drafts are deduped per `(profile_url, event_type)` with a `CATCHUP_EVENT_DEDUPE_DAYS` (30) cooldown, and a new event for a lead with an active sequence sends the card wish plus the `CATCHUP_ACK_REMINDER` assessment nudge as a one-off acknowledgment without touching the running sequence's event type, start anchor, or step index; a new event on a terminal Deal starts a fresh sequence. An opted-out lead gets the card wish plus `CATCHUP_OPTOUT_REFERRAL` (no survey nudge, no Deal/sequence).
5. **`handle_send_catchup`** — Sends one draft through the Catch Up dialog (waits for the server-driven compose box to replace its loader). If the lead already has an active (CONNECTED) Deal in the "Catch Up" campaign, the message is an acknowledgment only and the running sequence is left untouched; otherwise it creates/resets a CONNECTED Deal with a fresh sequence summary and lets the state hook enqueue the first follow-up.
6. **`handle_send_intro`** — The first-message pump for sequence campaigns. Sends message 0 from the campaign's sequence file, moves the Deal to CONNECTED (which enqueues its follow-up), and reschedules itself inside the daily work window.

## Finance Opt-Out

`linkedin/optout.py` owns the rule: a lead who explicitly refuses personal-finance discussion never receives follow-up, sequence, intro, or connect outreach again; the Catch Up handler still sends a greeting-only event wish plus referral line (no survey, no Deal). Detection runs on every newly synced inbound `ChatMessage` (`_sync_from_api` -> `is_finance_optout`) and, for paraphrases, the follow-up agent returns `finance_opt_out` in `FollowUpDecision`. The operator can also close a lead by replying with the codeword `best of luck in your finances`; any outgoing message containing it marks the lead opted out (`is_optout_codeword`). A daily, idempotent sweep (`scan_messages_for_optouts()`) runs at daemon startup over all stored messages — inbound refusal language plus the outgoing codeword — so softer or later-added signals are still applied before any task contacts the lead. `mark_finance_optout` sets `Lead.finance_opt_out`/`_at`/`_reason` and closes every non-terminal Deal as COMPLETED / `Outcome.OPTED_OUT`. Enforcement is layered: `send_raw_message` refuses at the action boundary, and the follow-up, sequence, intro, and connect handlers guard before any browser work; Catch Up bypasses `send_raw_message` via `send_catchup_message` for opted-out leads but sends only the wish + `CATCHUP_OPTOUT_REFERRAL`, with no survey or Deal; `get_leads_for_qualification` and `_deals_at_state` exclude opted-out leads, and `Lead.get_labeled_arrays` skips the opted-out Deals. `manage.py finance_optout --scan|--apply|--add` audits and backfills.

## Accepted Connections & Unfollow Suppression

`Lead.connected_at` is stamped when `set_profile_state()` enters `CONNECTED` (and backfilled by `crm.0013` from existing `Connected`/`Completed` Deals). `linkedin/unfollow.py` mirrors `optout.py`: `mark_unfollowed()` sets `Lead.unfollowed_no_contact` / `unfollowed_at` / `unfollowed_reason` and closes every non-terminal Deal as `COMPLETED` / `Outcome.UNFOLLOWED`. Enforcement matches `finance_opt_out`: `send_raw_message`, `follow_up`, `intro`, `connect`, `get_leads_for_qualification`, and `_deals_at_state` exclude unfollowed leads; `Lead.get_labeled_arrays` skips `Outcome.UNFOLLOWED`; Catch Up still sends the greeting-only event wish plus `CATCHUP_OPTOUT_REFERRAL` (no survey, no Deal). `merge_leads()` preserves `connected_at` (earliest) and unfollow flags. `manage.py sync_followers` (`--scan` / `--file`, dry-run by default, `--apply`, `--export`, `--min-coverage`, `--force`) compares accepted connections against `scan_followers_detailed()` in `actions/followers.py` (supports Load more pagination and reported total parsing), extracting `ACoA...` tokens from both URNs and encrypted `/in/ACoA...` follower URLs, aborting on empty or incomplete scans, and skipping null-URN leads on encrypted-only scans. `Lead` and `Deal` are registered in `linkedin/admin.py`.

## Sequence Campaigns

`Campaign.kind = "sequence"` replaces discovery with a deterministic outbound
sequence over an imported list:

1. `manage.py add_followers --campaign "Follower Nudge"` (or `--file` / `--scan`)
   creates url-only Leads and `READY_TO_MESSAGE` Deals.
2. `on_deal_state_entered` enqueues one deduplicated `send_intro` pump per campaign.
3. `handle_send_intro` sends message 0 from `Campaign.sequence_file`, records a
   `follow_up` action, moves the Deal to CONNECTED, and reschedules the pump
   with `message_delay_seconds()` — the campaign's `daily_message_limit` spread
   over the 3–4h message window. `Campaign.daily_message_limit` is a
   per-campaign cap under the account-wide `follow_up_daily_limit` (120).
4. The CONNECTED hook enqueues `follow_up`; `handle_follow_up` routes sequence
   campaigns to `tasks/sequence.py`, which sends the next markdown message at
   `SEQUENCE_INTERVALS` offsets. The offsets are absolute from `seq_started_at`
   (the intro send), so a step that goes out late does not shift the remaining
   days; `send_window=message_hour` steps wait for the hour unless it has
   already ended that day. Any inbound reply closes the Deal; an exhausted
   sequence closes it as `unresponsive`.

Catch Up is the first sequence campaign (`sequence_file = "catchup_messages.md"`);
its suggested first message is still sent through the Catch Up dialog, then the
same engine takes over. Sequence campaigns never create search keywords,
qualification models, or connect tasks (`_seed_connect_tasks` and
`_build_qualifiers` skip `kind == sequence`).

## Qualification ML Pipeline

GPR (sklearn, ConstantKernel * RBF) inside Pipeline(StandardScaler, GPR) with BALD active learning:

1. **Balance-driven selection** — n_negatives > n_positives → exploit (highest P); otherwise → explore (highest BALD).
2. **LLM decision** — All decisions via LLM (`qualify_lead.j2`). GP only for candidate selection and confidence gate.
3. **READY_TO_CONNECT gate** — P(f > 0.5) above `min_ready_to_connect_prob` (0.6) promotes QUALIFIED → READY_TO_CONNECT. When the ready pool is below `connect_supply_target` (30), the highest-probability QUALIFIED remainder is promoted regardless of the threshold; every QUALIFIED lead is already LLM-approved and the daily connect quota bounds the batch.

384-dim FastEmbed embeddings stored directly on Lead model, per-campaign GP models at ``Campaign.model_blob` (BinaryField, joblib-dumped with `compress=3`)`. Cold start returns None until >=2 labels of both classes.

## Django Apps

Three apps in `INSTALLED_APPS`:

- **`linkedin`** — Main app: Campaign (with users M2M), LinkedInProfile, SearchKeyword, ActionLog, Task models. All automation logic.
- **`crm`** — Lead (with embedding) and Deal models (in `crm/models/lead.py` and `crm/models/deal.py`). Also defines `Outcome` enum.
- **`chat`** — `ChatMessage` model (GenericForeignKey to any object, content, owner, answer_to threading, topic).

## CRM Data Model

- **SiteConfig** (`linkedin/models.py`) — Singleton (pk=1). `llm_provider` (TextChoices: openai/anthropic/google/groq/mistral/cohere/openai_compatible), `llm_api_key`, `ai_model`, `llm_api_base`. Accessed via `SiteConfig.load()`; `linkedin/llm.py:get_llm_model()` is the single factory that turns it into a `pydantic_ai.models.Model`.
- **Campaign** (`linkedin/models.py`) — `name` (unique), `users` (M2M to User), `product_docs`, `campaign_objective`, `booking_link`, `seed_public_ids` (JSONField), `kind` (`discovery`/`sequence`), `sequence_file` (markdown filename used by sequence campaigns), `daily_message_limit` (per-campaign daily cap, null = account limit only), `send_window` (`any`/`message_hour`).
- **LinkedInProfile** (`linkedin/models.py`) — 1:1 with User. `self_lead` FK to Lead (nullable, set on first self-profile discovery). Credentials, rate limits (`connect_daily_limit`, `connect_weekly_limit`, `follow_up_daily_limit`). Methods: `can_execute`/`record_action`/`mark_exhausted`. In-memory `_exhausted` dict for daily rate limit caching.
- **SearchKeyword** (`linkedin/models.py`) — FK to Campaign. `keyword`, `used`, `used_at`. Unique on `(campaign, keyword)`.
- **ActionLog** (`linkedin/models.py`) — FK to LinkedInProfile + Campaign. `action_type` (connect/follow_up), `created_at`. Composite index on `(linkedin_profile, action_type, created_at)`.
- **Lead** (`crm/models/lead.py`) — Per LinkedIn URL (`linkedin_url` = unique). `public_identifier` (derived from URL, unique). `urn` = unique CharField (LinkedIn entity URN, cached on first scrape). `embedding` = 384-dim float32 BinaryField (nullable). `disqualified` = permanent exclusion. `finance_opt_out`/`finance_opt_out_at`/`finance_opt_out_reason` = permanent finance-refusal flag set by `linkedin/optout.py`. The parsed profile dict, person name, and company name are **not stored** — they live only in memory for the lifetime of a scrape dict. Callers that need them re-scrape via `lead.get_profile(session)`. A scrape whose URN is already owned by another Lead (same member under a different slug alias) merges that owner row into the current Lead (`linkedin/db/leads.py:merge_leads`): the current Lead survives with its `public_identifier` (Deals and task payloads key on it), absorbing the URN, embedding, flags, Deals, ChatMessages, `self_lead` links and pending task lookups; same-campaign Deal conflicts keep the more advanced state. `manage.py dedupe_leads [--dry-run]` sweeps null-URN Leads through the same path. `embedding_array` property for numpy access. `embed_from_profile(profile)` computes + persists the embedding from an in-hand dict (skips the scrape). `get_labeled_arrays(campaign)` classmethod returns (X, y) for GP warm start. Labels: non-FAILED state → 1, FAILED+wrong_fit → 0, other FAILED → skipped, `opted_out` → skipped.
- **Deal** (`crm/models/deal.py`) — Per campaign (campaign-scoped via FK). `state` = CharField (ProfileState choices). `outcome` = CharField (Outcome choices: converted/not_interested/wrong_fit/no_budget/has_solution/bad_timing/unresponsive/unknown). `reason` = qualification reason (free text). `connect_attempts` = retry count. `backoff_hours` = check_pending backoff. `profile_summary` / `chat_summary` = JSONField fact lists (lazy, mem0-style, campaign-scoped). `creation_date`, `update_date`.
- **Task** (`linkedin/models.py`) — `task_type` (connect/check_pending/follow_up/send_intro/catchup_scan/send_catchup), `status` (pending/running/completed/failed), `scheduled_at`, `payload` (JSONField), `error`, `started_at`, `completed_at`. Composite index on `(status, scheduled_at)`.
- **DraftedCatchUp** (`linkedin/models.py`) — Per LinkedIn profile URL (unique). `name`, `event_type`, `draft_text`, `status` (pending/sent/skipped/failed), `attempts`, `created_at`, `sent_at`. Populated by the daily Catch Up scan; consumed by `send_catchup` tasks.
- **ChatMessage** (`chat/models.py`) — GenericForeignKey to any object. `content`, `owner`, `answer_to` (self FK), `topic` (self FK), `recipients`, `to` (M2M to User).

## Key Modules

- **`daemon.py`** — Worker loop with active-hours guard (`ENABLE_ACTIVE_HOURS` flag, `seconds_until_active()`), `_build_qualifiers()`, `_CloudPromoRotator`. Anchors the connect window and daily Catch Up scan to process start. Calls `scheduler.reconcile()` when the queue has no ready task.
- **`diagnostics.py`** — `failure_diagnostics()` context manager, `capture_failure()` saves page HTML/screenshot/traceback to `/tmp/openoutreach-diagnostics/`; `write_daemon_stop_report()` writes the last fatal daemon stop (reason, error, task fields, traceback) to `data/daemon-stop.txt`.
- **`tasks/scheduler.py`** — Single owner of Task row creation. Low-level `enqueue_*` (including `enqueue_send_intro`), state-transition hook `on_deal_state_entered`, `connect_delay_seconds`/`message_delay_seconds` pacing, `catchup_send_interval_seconds`, `seconds_until_message_window`, and `reconcile()`.
- **`tasks/connect.py`** — `handle_connect`, `ConnectStrategy`, window-based pacing (`connect_delay_seconds`).
- **`actions/catchup.py`** — Catch Up UI: `scan_catchup_cards()` reads name, suggested text, and profile URL straight from each card's `Message` button and `/in/` link (no dialog opening), `send_catchup_message()` waits for a *visible* compose box inside `dialog[open]` before sending (the closed legacy `msg-overlay` compose form stays in the DOM and must never be matched), `classify_event()` maps text to a sequence.
- **`tasks/catchup.py`** — `handle_catchup_scan`, `handle_send_catchup`, the "Catch Up" campaign helper, per-event draft dedupe, finance opt-out guard, and active-sequence acknowledgment handling.
- **`tasks/sequence.py`** — Deterministic sequence engine: `get_sequence_messages()`, `render_message()` (raises `SequenceTemplateError` on an unresolved `[placeholder]`), `handle_sequence_follow_up()`, `hand_off_to_agent()`, `is_handed_off()`, `SEQUENCE_INTERVALS = [0, 2, 6, 13, 20, 29, 44]`, `is_sequence_campaign()`. Event types with no matching `##` section fall back to the generic `## Catch Up` section; no section at all closes the Deal as `unknown`.
- **`tasks/intro.py`** — `handle_send_intro()`: one pump task per sequence campaign, paced inside the message hour, with 3-attempt failure handling.
- **`tasks/check_pending.py`** — `handle_check_pending`, exponential backoff.
- **`tasks/follow_up.py`** — `handle_follow_up`, rate limiting.
- **`pipeline/qualify.py`** — `run_qualification()`, `fetch_qualification_candidates()`.
- **`pipeline/search.py`** — `run_search()`, keyword management.
- **`pipeline/search_keywords.py`** — `generate_search_keywords()` via LLM.
- **`pipeline/ready_pool.py`** — GP confidence gate, `promote_to_ready()`.
- **`pipeline/pools.py`** — Composable generators: `search_source` → `qualify_source` → `ready_source`.
- **`ml/qualifier.py`** — `Qualifier` protocol, `BayesianQualifier`, `qualify_with_llm()`.
- **`ml/embeddings.py`** — FastEmbed utilities, `embed_text()`, `embed_texts()`.
- **`ml/profile_text.py`** — `build_profile_text()`.
- **`browser/session.py`** — `AccountSession`: linkedin_profile, page, context, browser, playwright. `campaigns` cached_property (list, via Campaign.users M2M). `ensure_browser()` launches/recovers browser: a Chromium renderer crash fires `page.on("crash")` -> `mark_page_crashed()`; a crashed page, closed page, or disconnected browser closes and relaunches from saved storage state. `close()` tears down context, browser, and playwright independently so a failed `context.close()` cannot leak Chromium processes. `self_profile` cached_property (re-discovers via Voyager on first access per session — no DB cache; one extra scrape per daemon restart). Cookie expiry check via `_maybe_refresh_cookies()`. `reauthenticate()` forces fresh login (close browser, clear saved cookies, re-launch).
- **`browser/registry.py`** — `get_or_create_session()`, `get_first_active_profile()`, `resolve_profile()`, `cli_parser()`/`cli_session()` (shared CLI bootstrap for `__main__` scripts).
- **`browser/login.py`** — `start_browser_session()` — browser launch + LinkedIn login; registers the page `crash` listener. A failed fresh login or rejected saved session closes the browser and raises `LoginFailedError` (daemon-fatal).
- **`browser/nav.py`** — Navigation, auto-discovery, `goto_page()`.
- **`db/leads.py`** — Lead CRUD, `get_leads_for_qualification()`, `disqualify_lead()`, `_cache_urn_from_profile()`.
- **`db/deals.py`** — Deal/state ops, `set_profile_state()`, `increment_connect_attempts()`.
- **`db/chat.py`** — `sync_conversation()`, `_sync_from_api()`, folds newly-synced messages into `Deal.chat_summary` via `update_chat_summary`.
- **`db/summaries.py`** — Single mem0-style LLM boundary. `materialize_profile_summary_if_missing(deal, session)` fires on first follow-up touch (one Voyager re-scrape per `(lead, campaign)` lifetime); `update_chat_summary(deal, new_messages)` folds newly-synced ChatMessages incrementally via `reconcile_facts`, which routes new facts through mem0's UPDATE prompt to apply ADD/UPDATE/DELETE/NONE events (mirrors `mem0/memory/main.py::Memory._add_to_vector_store` lines 594-700, with vector-store ops replaced by an in-memory dict because `Deal.chat_summary` is a flat list). `_format_messages_for_extraction` filters to incoming messages only, so `chat_summary` holds facts about the lead and a one-sided outgoing burst is a noop. `extract_facts(text, context)` runs `pydantic_ai.Agent(get_llm_model(), output_type=FactList)` against the vendored `_FACT_EXTRACTION_PROMPT`. mem0's `DEFAULT_UPDATE_MEMORY_PROMPT` and `get_update_memory_messages` live under `linkedin/vendor/mem0/configs/prompts.py` (mirrors upstream path so future syncs are a clean diff; pinned commit recorded in the file header).
- **`url_utils.py`** — `url_to_public_id()`, `public_id_to_url()` — LinkedIn URL ↔ public identifier conversion. Pure utility, no DB dependency.
- **`conf.py`** — Config constants, `CAMPAIGN_CONFIG`. LLM construction lives in `llm.py`.
- **`llm.py`** — `get_llm_model()` factory + `run_agent_sync(coro)` sync boundary. `get_llm_model()` reads `SiteConfig` and dispatches via per-provider builders (OpenAI / Anthropic / Google / Groq / Mistral / Cohere / openai_compatible) to the right `pydantic_ai.models.Model`. Call sites build `Agent(get_llm_model(), ...)` and invoke `run_agent_sync(agent.run(prompt))` — never `Agent.run_sync`, whose anyio portal leaves the caller's thread running-loop slot populated and poisons subsequent sync Playwright calls (`"using Playwright Sync API inside the asyncio loop"`). `run_agent_sync` drives the coroutine to completion on a short-lived worker thread with its own event loop; per-thread asyncio slots are independent, so the caller's thread stays clean regardless of what anyio / pytest-anyio / Jupyter / etc. did to it.
- **`exceptions.py`** — `AuthenticationError`, `TerminalStateError`, `SkipProfile`, `ReachedConnectionLimit`.
- **`onboarding.py`** — Interactive setup.
- **`agents/follow_up.py`** — Follow-up agent. Single LLM call with structured output (`FollowUpDecision`). Conversation is read in Python and injected into the prompt. No tool-calling loop.
- **`actions/`** — `connect.py` (`send_connection_request`), `status.py` (`get_connection_status`), `message.py` (`send_raw_message`), `profile.py` (profile extraction), `search.py` (LinkedIn search), `conversations.py` (`get_conversation`), `catchup.py` (Catch Up scan/send), `followers.py` (followers-page scan).
- **`api/client.py`** — `PlaywrightLinkedinAPI`: browser-context fetch (runs JS `fetch()` inside Playwright page for authentic headers). `timeout_ms` constructor param (default 30s). `get_profile()` with tenacity retry. `_fetch` catches a page-crash Playwright error, marks the session, relaunches via `ensure_browser()`, rebinds headers, and retries once.
- **`api/voyager.py`** — `LinkedInProfile` dataclass (url, urn, full_name, headline, positions, educations, country_code, supported_locales, connection_distance/degree). `parse_linkedin_voyager_response()`.
- **`api/newsletter.py`** — `subscribe_to_newsletter()` via Brevo form, `ensure_newsletter_subscription()`. No config parsing — subscribe_newsletter is a BooleanField.
- **`api/messaging/send.py`** — Send messages via Voyager messaging API.
- **`api/messaging/conversations.py`** — Fetch conversations/messages.
- **`api/messaging/utils.py`** — Shared helpers: `encode_urn()`, `check_response()`.
- **`setup/gdpr.py`** — `apply_gdpr_newsletter_override()`.
- **`setup/self_profile.py`** — `discover_self_profile()` — fetches self profile via Voyager API, sets `linkedin_profile.self_lead`.
- **`setup/seeds.py`** — User-provided seed profiles: parse URLs, create Leads + QUALIFIED Deals.
- **`setup/followers.py`** — Follower import: `parse_contacts()` (URL-only or Name+URL lines) and `create_sequence_deals()` (Leads + READY_TO_MESSAGE Deals, engagement guard).
- **`management/setup_crm.py`** — Idempotent CRM bootstrap (Site creation).
- **`admin.py`** — Django Admin: SiteConfig, Campaign, LinkedInProfile, SearchKeyword, ActionLog, Task, ChatMessage.
- **`django_settings.py`** — Django settings (SQLite at `data/db.sqlite3`). Apps: crm, chat, linkedin.


## Configuration

- **`SiteConfig`** (DB singleton) — `llm_provider` (required, defaults to `openai`; choices: `openai`/`anthropic`/`google`/`groq`/`mistral`/`cohere`/`openai_compatible`), `llm_api_key` (required), `ai_model` (required), `llm_api_base` (required only for `openai_compatible`). Editable via Django Admin.
- **`conf.py` schedule** — `ENABLE_ACTIVE_HOURS` (`True`), `ACTIVE_START_HOUR` (9), `ACTIVE_END_HOUR` (19), `ACTIVE_TIMEZONE` (system-local IANA name, falls back to "UTC"), `REST_DAYS` ((5, 6) = Sat+Sun). Daemon sleeps outside this window.
- **`conf.py:CAMPAIGN_CONFIG`** — `min_ready_to_connect_prob` (0.6), `connect_supply_target` (30), `min_positive_pool_prob` (0.20), `connect_delay_seconds` (10), `connect_no_candidate_delay_seconds` (60), `check_pending_recheck_after_hours` (24), `check_pending_jitter_factor` (0.2), `qualification_n_mc_samples` (100), `enrich_min_delay_seconds` (6), `enrich_max_delay_seconds` (10), `enrich_max_per_page` (10), `burst_min_seconds` (2700), `burst_max_seconds` (3900), `break_min_seconds` (600), `break_max_seconds` (1200), `min_action_interval` (120), `embedding_model` ("BAAI/bge-small-en-v1.5").
- **Prompt templates** (at `linkedin/templates/prompts/`) — `qualify_lead.j2` (temp 0.7), `search_keywords.j2` (temp 0.9), `follow_up_agent.j2`.
- **`requirements/`** — `base.txt`, `local.txt`, `production.txt`, `crm.txt` (empty — DjangoCRM installed via `--no-deps`).

## Docker

Both stages use `python:3.12-slim-bookworm`; Playwright is not the base image. The `deps` stage installs `requirements/${BUILD_ENV}.txt` with `uv pip --system` inside a BuildKit cache mount (`/root/.cache/uv`) with `UV_HTTP_TIMEOUT=120` / `UV_HTTP_RETRIES=10`, so a stalled PyPI CDN fetch does not fail the build and wheels survive between builds. The `runtime` stage copies the installed site-packages, installs `libatomic1` (required by the bundled Playwright Node driver — it is what runs `playwright install`, so the library must exist before that command can work), installs Playwright Chromium to `PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers`, adds the Xvfb/x11vnc/noVNC stack on port 5900, and runs as non-root user `ubuntu` (uid 1000). Dockerfile at `compose/linkedin/Dockerfile`; `local.yml` passes `BUILD_ENV=local`.

## CI/CD

- `tests.yml` — pytest in Docker on push to `master` and PRs.
- `deploy.yml` — Tests → build + push to `ghcr.io/eracle/openoutreach`. Tags: `latest`, `sha-<commit>`, semver.

## Dependencies

`requirements/` files. DjangoCRM's `mysqlclient` excluded via `--no-deps`. `uv pip install` for fast installs.

Core: `playwright`, `playwright-stealth`, `Django`, `django-crm-admin`, `pandas`, `pydantic-ai-slim` (with `openai`/`anthropic`/`google`/`groq`/`mistral`/`cohere`/`bedrock` extras), `jinja2`, `pydantic`, `jsonpath-ng`, `tendo`, `termcolor`, `tenacity`
ML: `scikit-learn`, `numpy`, `fastembed`, `joblib`