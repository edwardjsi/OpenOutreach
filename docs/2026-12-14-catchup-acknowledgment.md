# 2026-12-14 — Catch Up: Acknowledging a Second Event Mid-Sequence

Session notes for the changes made on 2026-12-14.

## Why

A Catch Up sequence sends LinkedIn's card suggestion, then six follow-up blocks
(Day 3–45) from `catchup_messages.md`. If another event card (birthday, work
anniversary, new position) appeared for the same person while that sequence was
running, it was dropped: the scan skipped any lead with a non-FAILED Catch Up
Deal, and `DraftedCatchUp.profile_url` was unique. The lead should instead get a
proper wish for the new event plus a reminder to take the 15-question
self-assessment, without disturbing the running sequence.

## What changed

- **Model / migration**: removed `unique=True` from `DraftedCatchUp.profile_url`
  (`linkedin/migrations/0016_drop_catchup_profile_url_unique.py`).
- **Scan** (`linkedin/tasks/catchup.py`): skips only finance opt-outs. Drafts
  are deduped per `(profile_url, event_type)`: a PENDING row is reused for
  retries, and a recent SENT/SKIPPED/FAILED row suppresses the same lingering
  card for `CATCHUP_EVENT_DEDUPE_DAYS` (30, `linkedin/conf.py`). Older rows are
  treated as a new occurrence (e.g. next year's birthday).
- **Card capture** (`linkedin/actions/catchup.py`): the `seen` set is keyed by
  `(profile_url, event_type)` so two different cards for the same person in one
  scan are both captured.
- **Send** (`linkedin/tasks/catchup.py`):
  - `_active_catchup_deal()` detects a CONNECTED Catch Up Deal.
  - Active sequence: send the card's wish plus `CATCHUP_ACK_REMINDER` ("worth a
    serious look when you get a few minutes — want me to send it over?") as a
    one-off acknowledgment. Record the FOLLOW_UP action and mark the draft SENT;
    leave `seq_event_type`, `seq_started_at`, and `seq_msg_index` untouched
    (no new Deal, no follow-up re-seed).
  - Terminal Deal (completed/failed): start a fresh sequence — reset summary
    keys and `seq_msg_index` to 0, clear `seq_handoff_at`/outcome/reason, set
    CONNECTED.
- **Docs**: updated `CLAUDE.md` and `ARCHITECTURE.md`; added `tests/test_catchup.py`
  coverage for the acknowledgment path, terminal restart, second-event scan, and
  same-event cooldown.

## Verification

- `pytest tests/test_catchup.py -q` — 38 passed.
- `pytest tests/test_optout.py tests/test_sequence_campaign.py -q` — 78 passed.
