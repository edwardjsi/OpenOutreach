# 2026-12-06 — Opt-out hardening and Catch Up policy

## Summary

Today's work closes three gaps in outreach safety and throughput:

1. Catch Up no longer withholds cards just because the person is in another
   campaign.
2. Opt-out detection now understands softer refusals ("my finances are taken
   care of", "I already have an advisor", "I don't need help").
3. A daily, idempotent sweep applies opt-outs before any task runs, and the
   operator can close a lead with a codeword reply.

The finance opt-out foundation (Lead flags, Deal outcome, send guards) was
already in the working tree; this session broadens and schedules it.

## Changes

### 1. Catch Up policy relaxed
`linkedin/tasks/catchup.py` — `_should_skip()` used to drop any card whose
person had a non-Failed Deal in *any* campaign. It now drops only:

- finance opt-outs, and
- leads already in the Catch Up campaign itself.

Leads engaged in IndianIT Pro-Outreach or any other campaign still receive the
catch-up. This closes the case where cards sat untouched on the Catch Up page
because the person was already in another pipeline. Trade-off accepted: a
catch-up sequence can now run alongside another campaign's messages for the
same person.

### 2. Broader opt-out detection
`linkedin/optout.py` — `_REFUSAL_PATTERNS` extended beyond explicit refusals
and unsubscribe language to also catch:

- "I already have a financial advisor / planner / manager"
- "My finances are taken care of / sorted / managed / all set"
- "I have someone who handles my investments"
- "I don't need any help / advice / assistance"
- "No need for financial advice"
- "I'm all set financially"

Each newly synced inbound message is checked at chat-sync time.

### 3. Daily opt-out sweep
`linkedin/optout.py` — new `scan_messages_for_optouts()` scans stored
`ChatMessage` rows in both directions: inbound refusal language and the
outgoing codeword below. `run_daemon` calls it first, before the Catch Up
preflight and the connect window, so an opt-out is applied before any task can
contact the lead. Idempotent and safe on every start.

### 4. Opt-out codeword
The operator can close a lead by replying with:

    best of luck in your finances

`is_optout_codeword()` matches it case-insensitively (in/with).
`_sync_from_api` checks newly synced *outgoing* messages and calls
`mark_finance_optout`; the daily sweep covers messages synced outside a live
follow-up.

Any opt-out sets `Lead.finance_opt_out=True`, closes every non-terminal Deal
as `Completed / opted_out`, and makes every send path refuse the lead
permanently.

## Verification

- `tests/test_optout.py` + `tests/test_catchup.py`: 84 passed.
- Full suite: 418 passed, 8 skipped, 1 failed —
  `tests/browser/test_connect_selectors.py`, a Playwright `Page.set_content`
  timeout unrelated to these changes.
- Dry-run of the new detector over 827 live inbound messages: 5 matches, all
  already opted out; no new false positives.

## Files touched

- `linkedin/tasks/catchup.py`
- `linkedin/optout.py`
- `linkedin/db/chat.py`
- `linkedin/daemon.py`
- `tests/test_catchup.py`
- `tests/test_optout.py`
- `CLAUDE.md`, `ARCHITECTURE.md`, `docs/profile_lifecycle.md`

## Known limits

- The sweep only sees messages already synced into `ChatMessage`. A message
  sent while the daemon is down is caught on the next sync/sweep after it
  lands in the DB. A daily full-inbox sync would close that gap.
- Opt-out application still honours `FINANCE_OPTOUT_GUARD_ENABLED` (currently
  `True`).
