# Sequence Campaigns

A sequence campaign messages a list you already have — followers, event
contacts, imported leads — without discovery, qualification, or connection
requests. Catch Up is one instance of this engine; follower nudges are another.

## How it works

1. You import contacts. Each gets a url-only `Lead` and a `READY_TO_MESSAGE`
   `Deal` in the campaign.
2. `send_intro` (one deduplicated pump per campaign) picks the oldest
   `READY_TO_MESSAGE` deal, renders message 0, sends it, and moves the deal to
   `CONNECTED`.
3. The `CONNECTED` hook enqueues `follow_up`. `handle_follow_up` routes the
   deal to the deterministic engine, which sends the next message at the
   configured day offsets.
4. Any inbound reply after the sequence started closes the deal (`COMPLETED`); replies from earlier conversations are ignored. After the last message the
   deal closes as `unresponsive`. A deal whose `seq_event_type` matches no `##`
   section (LinkedIn's Education cards, for example) is closed as
   `COMPLETED`/`unknown` right after its first message — no nudges are sent, and
   the birthday copy is never used as a fallback.

## Set up a follower nudge

1. Edit `follower_messages.md`. Quoted blocks are messages, in order. `[Name]`
   becomes the first name (`there` when unknown); `[Link]` becomes
   `Campaign.booking_link` (omit `[Link]` if you have no link).
2. Import contacts:

```bash
# Paste URLs (Ctrl-D when done)
.venv/bin/python manage.py add_followers --campaign "Follower Nudge"

# From a file: one URL per line, or "Name, URL"
.venv/bin/python manage.py add_followers --campaign "Follower Nudge" --file followers.txt

# Scrape the followers page (stop the daemon first — same account/browser)
.venv/bin/python manage.py add_followers --campaign "Follower Nudge" --scan --limit 2000
```

3. Start the daemon as usual. The campaign appears in Admin with
   `kind=sequence`.

## Pacing and safety

- The follower campaign is created with `daily_message_limit=30` and
  `send_window=message_hour`. Intros and nudges only run in the 3–4h message
  window, paced by `message_delay_seconds()` — 30 messages across the hour,
  roughly one every 2 minutes.
- `Campaign.daily_message_limit` sits under the account-wide
  `follow_up_daily_limit` (default 120), shared with Catch Up and discovery
  follow-ups. Catch Up has no per-campaign cap, so it is not crowded out.
- 1,600 contacts at 30/day is ~54 days. That is slow on purpose. LinkedIn
  flags accounts that message too fast; raising the limit is the main way to
  shorten it, and the main way to get restricted.
- Contacts with a non-FAILED Deal in another campaign are skipped by default
  (`--include-engaged` overrides). This prevents double-messaging someone who
  is already in a discovery campaign.
- An intro that cannot be sent is retried in the next pacing slot and marked
  FAILED after 3 attempts.
- Day offsets are anchored to the intro send time, not to the previous message.
  A nudge that goes out late is followed by the next step on its original
  calendar day, and a backlogged step never fires closer than the tightest gap
  in `SEQUENCE_INTERVALS` (2 days). A batched step whose message hour has
  already ended that day is sent immediately rather than slipping to tomorrow.

## Messageability caveat

LinkedIn lets you DM 1st-degree connections (and some open profiles). A
"follower" who does not follow you back is not necessarily messageable. If a
large share of the list fails, the deals will land in FAILED with
`Intro message could not be sent (profile may not be messageable)`. Check a
few by hand before importing all 1,600.

## Adding a different sequence

Create a markdown file with `## Section` and quoted blocks, then create a
campaign whose `sequence_file` points at it (Admin → Campaign, or
`add_followers --campaign <name>` uses `follower_messages.md` by default).
Day offsets are shared: `SEQUENCE_INTERVALS` in `linkedin/tasks/sequence.py`;
a file with fewer messages simply stops earlier. Offsets count days from the
intro send (`seq_started_at`), so `[0, 2, 6]` lands on the intro day, then
days 3 and 7.