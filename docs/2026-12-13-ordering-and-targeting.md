# 2026-12-13 — Daily Ordering and Targeting Rework

Session notes for the changes made on 2026-12-13 and the state to resume from
on 2026-12-14. The deterministic numbers for the day live in
`docs/2026-12-13-work-log.md`.

## Why

- The daemon sent **14 connects against a 30/day quota**, although only
  **109/210** of the weekly quota was used. The connect window opened at
  daemon start and the first ~50 minutes went to clearing a 200-task backlog
  of follow-ups / check_pending and three Catch Up sends. Connects then ran
  at ~4–5 minutes per invite until the 2-hour window closed.
- The candidate pool looked DevOps-heavy. It is not a rule: the objective and
  product docs say "Indian IT professionals, 25–43, Tier 1–3". The skew comes
  from the harvested pool (19,003 leads, 17,624 never qualified) and the GP
  exploit mode preferring embedding-similar profiles.
- People search had **no location filter**, so qualification calls were spent
  rejecting profiles in the US, UK, and Denmark.
- The only stored keywords were "indian it professionals" and "indian software
  engineers", and the pipeline almost never consumed them because the
  unlabelled pool never ran dry.

## What changed

### 1. Explicit task priority (the daily order)

`Task.priority` (migration `0014_task_priority`, backfill `0015`):

| task | priority |
|---|---|
| `catchup_scan` | 50 |
| `send_catchup` | 40 |
| `connect` | 30 |
| `check_pending` | 20 |
| `send_intro` / `follow_up` | 10 |

- `TaskQuerySet.claim_next()` picks the highest priority among rows that are
  already due.
- `seconds_to_next()` still sleeps to the **earliest due** row, so a low-priority
  task cannot be skipped because a high-priority task is scheduled later.
- Existing pending rows were backfilled by migration `0015`.

### 2. Catch Ups always finish first

- Removed `CATCHUP_PRIORITY_THRESHOLD`; the send batch always owns the first
  slot of the day.
- `catchup_send_interval_seconds()` compresses the batch: floor 60s, cap 180s,
  whole batch capped at 45 minutes (`CATCHUP_BATCH_MAX_SECONDS=2700`).
- `handle_catchup_scan` aligns pending connects behind the batch and calls
  `scheduler.reanchor_connect_window()` to anchor the connect window at the
  batch end, so the full quota still fits.
- `_seed_connect_tasks()` holds a new connect task until the last scheduled
  Catch Up send (via `seconds_until_catchup_batch_done()`).
- `run_daemon` applies the same delay when it re-anchors on a restart mid-batch.

### 3. Connects get the full quota; follow-ups wait

- `CONNECT_WINDOW_HOURS` 2 → **2.5** (30 invites × ~5 minutes each, which is
  what scrape + LLM qualification + send actually costs).
- `handle_follow_up` now re-queues itself
  (`follow_up_connect_phase_recheck_seconds`, 600s) while
  `scheduler.connect_phase_active()` is true: quota left, window open, connect
  task pending. This makes the order catchups → connects → follow-ups real,
  not best-effort.
- Trade-off accepted: a lead reply that arrives during the connect phase waits
  up to ~2.5 hours.
- Run summary now warns against the actual quota instead of a hardcoded 20.

### 4. Broader, cleaner discovery

- `linkedin/actions/search.py` sends `geoUrn=102713980` (India) with every
  People search (`conf.py:SEARCH_GEO_URN`).
- `linkedin/pipeline/search_keywords.py:ROLE_KEYWORDS` — 15 engineering roles
  (software engineer, backend, frontend, full stack, Java, Python, data, DevOps,
  cloud, SRE, QA automation, tech lead, engineering manager, …).
- `manage.py seed_search_keywords [--campaign ID] [--reset]` seeds them on every
  discovery campaign. Idempotent.
- `linkedin/pipeline/pools.py` consumes one keyword every
  `CAMPAIGN_CONFIG["search_every_n_labels"]` (10) labels even when the pool still
  scores above the threshold, so the GP cannot keep cherry-picking one
  neighbourhood.

### 5. Tooling and docs

- `Makefile`: `run`, `setup`, and `admin` now call `.venv/bin/python`; bare
  `python` does not exist on this machine (`make` err 127).
- `CLAUDE.md` and `ARCHITECTURE.md` updated for priority, window length,
  catchup-first anchoring, geo filter, and keyword seeding.
- Tests updated (`test_connect_window`, `test_catchup`, `test_sequence_campaign`)
  and added (priority claim order, unconditional re-anchor).
  Full suite: **428 passed, 8 skipped**.
- Applied to `data/db.sqlite3`: migrations `0014` + `0015`, then
  `seed_search_keywords` added 15 keywords to IndianIT Pro-Outreach.

## Live verification (night of 2026-12-13 → 14)

- Daemon restarted 23:59 IST; window re-anchored to 23:19 IST (old one had closed
  at 16:40).
- 5 invites sent after local midnight: 00:05, 00:15, 00:27, 00:35, 00:43 IST.
  No failures. One pump cycle found an already-invited candidate and only moved
  the Deal state — expected.
- Every due follow-up logged `connect phase active — deferring`; none was sent
  inside the connect phase.
- The window still ended at 01:49 IST because it was anchored the previous
  evening, so only ~12 of 30 could land on Dec 14 from that process.

## Resume plan — 2026-12-14

```bash
cd ~/OpenOutreach
make run        # starts at ~09:00 IST
```

Expected sequence:

1. Catch-up scan runs at startup (today's pending fallback scan is pulled
   forward), batch sends first, compressed to ≤45 minutes.
2. Connect window opens at the batch end. Quota already has 5 used, so **25
   invites** spread over 2.5h.
3. Follow-ups drain after the quota is spent.
4. Process exits by itself after 4.2h (~13:15 if started at 09:00).

Watch for in the log:

- `Connect target missed: n/30` — supply or pacing problem.
- `Connect UI failed ... attempt 2/2` — second consecutive failure trips the
  circuit breaker and parks connects until the next window.
- Qualification acceptance rate — the India geo filter should cut the
  foreign-profile rejections.

## Open items

- The changes are **uncommitted** (`git status` is dirty).
- `CompanyTarget` exists in the schema but has no references in the code; it
  would need wiring for company-seeded discovery.
- The 25–43 age band is not checkable from LinkedIn; the LLM infers it from
  experience, which produced inconsistent calls (11+ years accepted, 5+ years
  rejected). Consider making it guidance rather than a hard criterion.
- `ENABLE_ACTIVE_HOURS` is `False`, so an overnight process will message at
  2–4am. Either start it in the morning, add a systemd timer/cron, or enable
  active hours (09:00–19:00).
- Follow-up replies wait behind the connect phase by design; revisit if reply
  latency matters more than connect throughput.
