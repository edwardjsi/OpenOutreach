# 2026-12-01 — Connect throughput plan: Catch Up first, then 20–30 connects

Status: **approved and executing** (2026-12-01). Written by the assistant on
2026-12-01 from `data/db.sqlite3` and the scheduler code at `HEAD = 22ea923`.
Revised the same day to add F6 (permanent finance opt-out) at the user's request.

Goal: every day either (a) there is a real Catch Up backlog and catchups go first, or
(b) the day produces **20–30 recorded connects**. Yesterday's 11 connects with 19 of 30
quota unspent is the failure this plan removes. F6 removes a second failure: leads who
explicitly refused finance outreach kept receiving it.

---

## 1. What the data says

### 1.1 Yesterday was not quota-bound; the window expired

- `ActionLog` connects on 2026-11-30: **11**, against `connect_daily_limit = 30`.
- `LinkedInProfile.connect_window_anchor = 2026-11-30 11:10:08 UTC` →
  window `11:10–13:10 UTC`.
- First connect action: `12:24:03 UTC`. Last: `13:12:37 UTC`.
- The 12th connect task then computed `remaining_quota = 19`, saw
  `now > window_end`, and rescheduled to **tomorrow 11:10**.

So 19 connects were lost to a window that expired while the daemon was still working.
That is the proximate cause of "just 11".

### 1.2 The ready pool is gated shut

- Deals at `READY_TO_CONNECT`: **0**. Deals stuck at `QUALIFIED`: **32**
  (16 created 2026-09-18, 9 created 2026-09-17, 7 created 2026-11-30).
- `linkedin/pipeline/ready_pool.py:promote_to_ready()` only promotes QUALIFIED profiles
  whose `P(f>0.5) > min_ready_to_connect_prob`, which is **0.9** in
  `linkedin/conf.py:CAMPAIGN_CONFIG`.
- Consequence: each connect falls back to qualification loops (one scrape + embedding +
  LLM call per iteration) and the 25 September profiles never become connectable.

### 1.3 Candidate supply is not the problem

- Leads with **no Deal at all**: 16,073. Leads with embeddings and no Deal: 108 from
  2026-11-30 alone.
- Unused `SearchKeyword` rows: 2 ("indian it professionals", "indian software engineers").
- `connect_no_candidate_delay_seconds = 300` still burns 5 minutes of the 2-hour window
  every time the ready pool comes up dry.

### 1.4 Catch Up backlog is small

- `DraftedCatchUp`: 190 `sent`, 3 `skipped`, **0 `pending`**.
- Sends per day, last 8 days: 1, 8, 3, 3, 5, 22, 1, 5.
- Yesterday: 5 cards captured, 5 sent.
- Today's cards are unknown until the daily scan runs. The pending scan row is scheduled
  for 18:50 IST today; the plan moves it to daemon start so the list is known **before**
  the connect volume is decided.

### 1.5 Weekly headroom

`connect_weekly_limit = 210` counts the **calendar week** (since Monday). This week has
11 connects used (2026-11-30) and 210 available, so 30/day for the rest of the week is
safe. 30/day × 7 days = 210 exactly, so the cap only binds on a fully worked Sunday.

---

## 2. Daily rule (the decision the user asked for)

Add to `linkedin/conf.py`:

```python
CATCHUP_PRIORITY_THRESHOLD = 15   # cards; tune after a week of data
CATCHUP_PREFLIGHT_DELAY_SECONDS = 120
```

- **Scan first.** At daemon start, today's Catch Up scan runs before any connect.
  The log prints the backlog: `Catch Up backlog: N card(s): <names>`.
- **If `N >= 15`** — catchups first. Their send batch is queued, pending connect tasks
  are pushed behind the batch, and connects are best-effort for the rest of the window
  (may land below 20; acceptable per the rule).
- **If `N < 15`** — connects first. Catchup sends are spread in the background as today;
  the connect target is **20–30**.

Catchups consume the `follow_up` quota (120/day), not the connect quota, so the two
targets do not compete for rate limit — only for wall clock.

---

## 3. Changes

### F1 — Re-anchor a stale connect window (fixes yesterday's loss)

`linkedin/tasks/scheduler.py:open_connect_window()`

If the stored anchor is from today **but the window has already ended**
(`now >= anchor + CONNECT_WINDOW_HOURS`), re-anchor to `now` and return `True` (which
makes `run_daemon` call `align_pending_connects()`). Safe because the hard cap is
`ActionLog`-counted (`connect_daily_limit`), so a restart can never exceed 30 actions.

- Same-day restart **inside** the window still reuses the anchor (no second batch).
- Same-day restart **after** the window re-opens it and continues toward the quota.

Tests (`tests/test_connect_window.py`):

- update `test_same_day_restart_reuses_the_anchor` to restart 30 minutes later;
- add `test_same_day_restart_after_window_reanchors`.

### F2 — Ready-pool supply floor (fixes the 0.9 gate)

`linkedin/conf.py`, `linkedin/pipeline/ready_pool.py`, `linkedin/pipeline/pools.py`

- `CAMPAIGN_CONFIG["min_ready_to_connect_prob"]`: **0.9 → 0.6**.
- Add `CAMPAIGN_CONFIG["connect_supply_target"]: 30`.
- `promote_to_ready(session, qualifier, threshold, min_supply=0)`:
  promote profiles above `threshold` as today; then, if
  `len(READY_TO_CONNECT) < min_supply`, promote the highest-`P` remaining QUALIFIED
  profiles until the pool reaches `min_supply`. Log each as
  `READY_TO_CONNECT (supply floor, P=…)`.
- `ready_source()` passes `min_supply=CAMPAIGN_CONFIG["connect_supply_target"]`.

Rationale: every QUALIFIED deal is already LLM-approved for this campaign. The GP gate
is a ranker, not a quality bar; the connect quota bounds the day. The floor guarantees
the batch has candidates instead of spending the window on qualification loops.

Test: `tests/test_ready_pool.py::test_supply_floor_promotes_top_qualified` — threshold
0.9, probs `[0.30, 0.20]`, `min_supply=1` → exactly the 0.30 profile is promoted.

### F3 — Shorter dry-pool retry

`linkedin/conf.py`: `connect_no_candidate_delay_seconds`: **300 → 60**.

### F4 — Catch Up scan first, then decide

- `linkedin/tasks/scheduler.py`
  - `seed_catchup_scan()` (public; renamed from `_seed_catchup_scan`) — unchanged logic.
  - `catchup_scan_ran_today()` — True when a `CATCHUP_SCAN` task **STARTED** today
    (`started_at >= local midnight`, status COMPLETED or RUNNING). RUNNING matters
    because the scan handler re-enqueues its successor while its own row is RUNNING.
  - `align_pending_catchup_scans()` — pull a pending scan to `now` at daemon start when
    today's scan has not run (was `now + catchup_scan_delay_seconds()`).
  - `catchup_scan_delay_seconds()` — when today's scan already ran, skip to tomorrow's
    slot instead of returning today's post-window time.
  - `align_pending_connects(now=None, delay_seconds=0)` — new offset parameter.
  - `push_pending_connects(delay_seconds)` — push all pending connect tasks back by
    `delay_seconds` (used when catchups take priority).
- `linkedin/tasks/catchup.py:handle_catchup_scan()`
  - Log the backlog and mode:
    `Catch Up backlog: N card(s) — catchups first` / `— below threshold, connects first`.
  - When `len(eligible) >= CATCHUP_PRIORITY_THRESHOLD`, call
    `push_pending_connects((len(eligible) - 1) * spacing + 60)`.
- `linkedin/daemon.py:run_daemon()`
  - Startup order: `seed_catchup_scan()` → `align_pending_catchup_scans()` →
    `_run_catchup_preflight(session)` (claims and runs the scan synchronously) →
    open window → `align_pending_connects(delay=0)`.
  - The synchronous preflight matters because the queue can hold hundreds of overdue
    follow-ups; scheduled_at order alone would let them run before the scan.

### F5 — End-of-run audit line

`linkedin/daemon.py`: helper `log_run_summary(session)` called on the `runtime.expired()`
branch. Logs today's connects vs quota (target 20–30), cards captured, catchups sent,
and a WARNING when connects `< 20` and the catchup backlog was below threshold.

`ActionLog` uses UTC midnight for the daily count; the audit uses the same window so the
number matches `remaining_quota`.

### F6 — Permanent finance opt-out (added 2026-12-01)

**The rule.** If a contact explicitly says they do not want to discuss personal finance,
no personal-finance message is ever sent to them again. In this deployment every
campaign is finance outreach, so the flag ends all outreach for that lead. If a
non-finance campaign is ever added, the guard is re-scoped by campaign content rather
than lifted.

**Evidence the current code violates it.** Straight from `ChatMessage`:

- `sharanjeetaulakh` (lead 7670) — 2026-11-10 07:41 UTC:
  "I appreciate your concern, but I prefer to keep my financial planning private. I'm
  not looking to discuss my personal income or financial situation. Thank you for
  understanding."
  - The agent sent another finance question on 2026-11-11 08:09.
  - The lead repeated: "I prefer to keep my personal financial matters private. Thank
    you for understanding. Let's keep our conversation general…"
  - The agent sent another finance question on 2026-11-21 07:34.
  - Deal closed 2026-11-29 as `unresponsive`.
- `venkatesh-athiyannan-07a95950` (lead 15894) —
  - 2026-11-18: "Sorry i was not looking for any financial planning now" → 2 more
    finance messages.
  - 2026-11-21: "Sir i am not doing any financial planning right now" → 2 more.
  - 2026-11-25: "Sir, I am not looking for any financial advice now. thank you".
  - Deal closed 2026-11-27 as `not_interested`.

The agent treated each refusal as an objection to overcome: the prompt has no hard
opt-out rule, and no lead-level exclusion exists in the scheduler.

**Detection — two layers.**

- New `linkedin/optout.py`:
  - `is_finance_optout(text)` — regex over first-person refusals whose object is
    personal finance: discuss / talk / share / keep private + finance / financial /
    money / income / investment / financial planning / financial advice. Matches both
    real messages above; does **not** match third-party uses such as "cost is an
    engineering concern, not just a finance one".
  - `mark_finance_optout(lead, reason, evidence, source)` — idempotent; sets the Lead
    fields, closes every non-terminal Deal as `COMPLETED` / `opted_out`, logs the
    snippet.
  - `is_finance_opted_out(public_identifier)` — short indexed query for send guards.
  - `close_opted_out_deals(lead)`.
- `linkedin/db/chat.py::_sync_from_api` — on every newly created inbound ChatMessage,
  run `is_finance_optout`; a hit marks the lead immediately, in the same sync that
  precedes any agent decision or sequence step. This covers both campaign kinds.
- LLM layer: `FollowUpDecision.finance_opt_out: bool` + a prompt rule — if the lead has
  ever said they do not want to discuss personal finance, never ask again; set
  `finance_opt_out=true` and `mark_completed` with `outcome=opted_out`.
  `handle_follow_up` persists the flag and closes the deal when the agent reports it.
  This catches paraphrases the regex misses.

**Persistence.**

- `crm/models/lead.py`: `finance_opt_out` (bool, default False),
  `finance_opt_out_at` (nullable datetime), `finance_opt_out_reason` (text).
- `crm/models/deal.py`: `Outcome.OPTED_OUT = "opted_out"`.
- One generated migration covers both:
  `crm/migrations/0011_lead_finance_opt_out_lead_finance_opt_out_at_and_more.py`.
- `Lead.get_labeled_arrays` skips `OPTED_OUT` deals so a refusal is not learned as a
  positive GP label.

**Enforcement — every path that can produce a message.**

- `linkedin/actions/message.py:send_raw_message` — last line of defence: look up the
  lead by `public_identifier`; if opted out, log and return `False`. Agent, sequence,
  and intro sends all pass through it.
- `linkedin/tasks/follow_up.py:handle_follow_up` — before the quota check: if opted
  out, close the deal and return.
- `linkedin/tasks/sequence.py:handle_sequence_follow_up` — before handoff, render, or
  send.
- `linkedin/tasks/intro.py:handle_send_intro` — skip the deal, close it, continue the
  pump.
- `linkedin/tasks/connect.py:handle_connect` — after candidate selection, skip an
  opted-out lead instead of sending a connection request.
- `linkedin/tasks/catchup.py` — `_should_skip` returns True for opted-out leads;
  `handle_send_catchup` marks the draft `SKIPPED`.
- `linkedin/db/leads.py:get_leads_for_qualification` — exclude opted-out leads.
- `linkedin/db/deals.py:_deals_at_state` — exclude opted-out leads from the
  QUALIFIED / READY pools.

**Backfill.**

`manage.py finance_optout --scan` prints every existing inbound message that matches,
with lead, date, and snippet. `--apply` marks them and closes active deals. Expected
against the current DB: `sharanjeetaulakh`, `venkatesh-athiyannan-07a95950` (both already
closed, but they must never be re-queued). Manual path:
`manage.py finance_optout --add <public_id> --reason "..."` for cases spotted in Admin.

**Tests.** `tests/test_optout.py` — true/false-positive corpus with both real messages
and the engineering counter-example; idempotent marking; deal closure; `send_raw_message`
refusal; follow-up / sequence / intro / connect / catchup guards; qualification
exclusion; GP-label skip; backfill scan.

**Interaction with F4.** An opted-out lead is skipped by `_should_skip`, so a Catch Up
card for them never becomes a draft.

---

## 4. Execution runbook (after approval)

1. Stop any running daemon: `docker compose -f local.yml ps` and `docker compose -f
   local.yml stop`, or `pgrep -f rundaemon`.
2. Apply F1–F6 and the tests.
3. Run `manage.py makemigrations crm` (generates the Lead fields + Outcome
   migration) and `manage.py migrate`.
4. Targeted tests: `.venv/bin/pytest tests/test_connect_window.py
   tests/test_ready_pool.py tests/test_catchup.py tests/test_reconcile.py
   tests/test_optout.py -q`, then full `make test`.
5. Backfill: `manage.py finance_optout --scan`, review the list, then
   `manage.py finance_optout --apply`.
6. Update `CLAUDE.md` and `ARCHITECTURE.md` for the new knobs, the Lead fields, and the
   opt-out rule (repo rule).
7. Start the daemon: `make up` (Docker) or `.venv/bin/python manage.py rundaemon`.
8. Watch the first 5 minutes of logs:
   - `Catch Up backlog: N card(s): …` — record the list in this file;
   - `Open connect window …` with a **fresh** anchor;
   - first `▶ connect` line right after the scan.
9. Mid-run check (~45 min in), read-only SQL:
   `SELECT count(*) FROM linkedin_actionlog WHERE action_type='connect' AND
   created_at >= date('now');`
   - on pace for 20+ → no action;
   - under half the pace → check `READY_TO_CONNECT` depth and the last connect task
     delay; if supply is empty, the qualification loop is the constraint (report, do not
     silently lower quality).
10. End of run: `make worklog`, then append the outcome (connects, catchup cards/sent,
    opt-outs applied, window anchors) to this file.

## 5. Verification / exit criteria

- Today's `ActionLog` connect count is **20–30**, or the log shows
  `Catch Up backlog: N card(s) — catchups first` with `N >= 15` and the catchup batch
  completed before connects.
- No connect task reschedules to tomorrow while `remaining_quota > 0` and the window is
  open.
- The 32-profile QUALIFIED backlog drains into `READY_TO_CONNECT` / `CONNECTED` instead
  of sitting unchanged.
- `finance_optout --scan` returns no messages sent to an opted-out lead after the
  refusal; both known leads are flagged and their Deals carry `outcome=opted_out`.
- `make test` green, including the new `tests/test_optout.py`.

## 6. Rollback

- Revert the config values (`min_ready_to_connect_prob` 0.6, dry-pool delay 60, catchup
  threshold) in `linkedin/conf.py`; no migration involved.
- F6 rollback is deliberately hard: unset `Lead.finance_opt_out` only by hand in Admin.
  The shipped default must stay "once refused, never again".
- Stop the daemon. Pending connect tasks already pushed by F4 are harmless — the next
  daemon start re-aligns them.
- Delete this file if the plan is abandoned.

## 7. Risks and limits

- **Quality drift:** the supply floor connects LLM-approved leads that the GP ranks
  low. Bounded by the daily quota and monitorable via response rate; revert F2 first if
  reply quality drops.
- **2-hour window capacity:** at ~4 minutes per connect plus one 10–20 minute human
  rhythm break, the realistic band is **20–26**. 30 is the cap, not a guarantee. If 30
  must be consistent, extend `CONNECT_WINDOW_HOURS` to 2.5 and shift the message window
  by 30 minutes — a separate schedule change, not part of this plan.
- **Opt-out false positives:** the regex requires a first-person refusal plus a
  personal-finance object, and the LLM layer confirms paraphrases. A false positive
  permanently blocks a lead, so `--scan` must be reviewed before `--apply` and every
  auto-mark logs the exact snippet as evidence.
- **Scan timing:** cards are snapshotted at daemon start instead of after the connect
  window. New events later in the day appear on tomorrow's scan.
- **Local-day vs UTC-day:** the window rolls over on `timezone.localdate` (IST) while
  quota counts roll over at UTC midnight (05:30 IST). A run that crosses 05:30 IST sees
  a quota reset; the window does not reset until local midnight. Unchanged by this plan,
  noted for the audit.

---

## 8. Execution log — 2026-12-01

- **10:33 IST** — Docker daemon started (image rebuilt; `data/` mounted).
- **10:34:30** — Catch Up preflight scan ran **before** the queue: 11 cards, 2
  eligible — **Jugal Suthar**, **Elamathi R**. 2 < `CATCHUP_PRIORITY_THRESHOLD`, so
  the log reported `below threshold, connects first`; both sends were queued behind
  the connect phase.
- **10:34:30** — Finance opt-out backfill applied: `sharanjeetaulakh` and
  `venkatesh-athiyannan-07a95950` flagged; both Deals relabelled
  `COMPLETED` / `opted_out`.
- **10:42:32** — First connect: `priya-chauhan-a9588b194` (P=0.715). The F2 supply
  floor promoted 30 QUALIFIED deals to READY_TO_CONNECT in one pass, confirming the
  0.9 gate was the supply bottleneck.
- **Tests** — 392 passed, 8 skipped. One pre-existing browser-fixture test
  (`tests/browser/test_connect_selectors.py::…prachi-pandey…`) times out on
  `Page.set_content` (30s); it is untouched by this change.
- **10:45–12:33 IST** — connects ran continuously at ~4 min spacing and stopped at
  the window boundary, not on quota: **24 connects** (24/30 daily, 35/210 weekly).
- **Catch Up sends** — Jugal Suthar 10:42, Elamathi R 12:04; both delivered.
- **14:57 IST** — daemon exited cleanly after 4.2h. Audit line:
  `Run summary — connects 24/30 (target 20–30); Catch Up 2 card(s), 2 sent`.
- **Outcome** — target met (20–30). Two `check_pending` failures today
  (`jayeshinamdar`, `samroshanisaiah`); reconcile retries them.

