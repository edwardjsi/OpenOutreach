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
- **Scan** (`linkedin/tasks/catchup.py`): captures every card with a profile URL
  (no lead-level skip; opted-out leads are included). Drafts are deduped per
  `(profile_url, event_type)`: a PENDING row is reused for retries, and a recent
  SENT/SKIPPED/FAILED row suppresses the same lingering card for
  `CATCHUP_EVENT_DEDUPE_DAYS` (30, `linkedin/conf.py`). Older rows are treated as
  a new occurrence (e.g. next year's birthday).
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

## Opted-out leads

Opted-out leads are no longer skipped at scan or send. On a future event card,
`handle_send_catchup` sends the card's wish plus `CATCHUP_OPTOUT_REFERRAL` (a
light referral line: pass my name along, no pressure), records the FOLLOW_UP
action, and marks the draft SENT. No survey reminder, no Deal, and no sequence
are created for them.

The card's wish is whatever LinkedIn wrote for that event, so birthday, work
anniversary, and new-position cards all work the same way. Examples:

```
Happy birthday!

Small note: if someone you know is looking for a plain-English second opinion on their retirement planning, feel free to pass my name along — no pressure at all.
```

```
Congrats on your 5 year anniversary at Tata Consultancy Services!

Small note: if someone you know is looking for a plain-English second opinion on their retirement planning, feel free to pass my name along — no pressure at all.
```

```
Congrats on starting your new role at Wipro!

Small note: if someone you know is looking for a plain-English second opinion on their retirement planning, feel free to pass my name along — no pressure at all.
```

The opt-out rule still blocks follow-up, sequence, intro, and connect outreach
through `send_raw_message`; Catch Up uses its own `send_catchup_message` path for
this greeting-only exception.

## Log countdown

`ColoredFormatter` now appends a daemon-stop countdown (`[HH:MM:SS left]`) after
the IST timestamp on every log line; `run_daemon` wires the deadline from
`RuntimeLimit.remaining()`, and the suffix is omitted when
`DAEMON_MAX_RUNTIME_HOURS` is `None`.

## Verification

- `pytest tests/test_catchup.py -q` — 39 passed.
- `pytest tests/test_optout.py -q` — 48 passed.
