# 2026-11-27 — Catch Up funnel: root cause and remediation

Written by the assistant on 2026-11-27. Companion to `docs/2026-11-27-work-log.md`
(auto-generated, deterministic). This file records what was diagnosed, what was
changed, what was executed against the live database, and how to audit or revert
each claim.

Baseline before this work: `HEAD = 0e794fb`. The Catch Up change is committed as
`cf293ec`. The Docker build hardening from earlier in the same session was already
dirty in the tree and was committed separately as `6dfe459`, so the two revert
independently.

---

## 1. What the data showed before any change

Measured directly from `data/db.sqlite3`.

### Both campaigns

- 2,807 outgoing / 745 incoming `ChatMessage` rows; 923 threads messaged, 348 with
  at least one reply (37.7%).
- Zero deals in any campaign had `outcome = converted`.

### Discovery campaign (id 3, "IndianIT Pro-Outreach")

- 196 deals past connection (156 Connected + 40 Completed), 57 threads replied,
  33 with two or more inbound messages, 24 with three or more.
- Closed deals: 36 `unresponsive`, 2 `replied`, 1 `has_solution`, 1 `not_interested`,
  0 `converted`.
- Outgoing messages were pure interview questions. Sample, lead `6`:

```
IN : target 15-18 LPA, emergency fund, reduce high-interest commitments, review every 3-6 months
OUT: ...I'm curious: what inflation rate are you using to plan...?
OUT: ...how often do you check in on your financial goals...?
OUT: ...how often do you find yourself checking in...?
IN : I prefer to review every 3-6 months...
OUT: ...do you factor in potential major expenses, like children's education...?
OUT: ...do you also take into account the potential impact of inflation...?
```

### Catch Up campaign (id 5)

- 176 messages sent since 2026-10-08; 94 deals closed as `Replied`
  (87 `Replied to sequence` + 7 `Replied to catch-up`), every one
  `outcome = unknown`.
- **74 of those 94 had the lead's message as the last message on the thread** —
  closed with the question unanswered.
- 106 threads had at least one inbound reply (39 with two or more).
- 102 deals Failed, all before 2026-11-06, 93 of them LLM `wrong_fit` rejections
  whose reasons cite "the campaign objective of automated catch up follow-ups" —
  the blank campaign's placeholder objective was used as a product description.
  Historical, no failures in the seven days before this change.

---

## 2. Root causes, with the exact lines

### 2.1 A reply was a kill signal

`linkedin/tasks/sequence.py` (pre-change, reply branch): any inbound message after
`seq_started_at` set the Deal to `COMPLETED` / `UNKNOWN` / reason `Replied to
sequence` and returned. No reply, no LLM handoff, no ask. Because
`handle_follow_up` routed every sequence campaign to that file, the follow-up
agent never saw a Catch Up thread.

### 2.2 The nudge referenced a message that was never sent

`linkedin/tasks/catchup.py` sends LinkedIn's card suggestion as the intro
(e.g. "Congrats on your 2 year anniversary at HCLTech!") and sets
`seq_msg_index = 0`. The next send is index 1 — the Day-3 block, which said
"Didn't hear back on the assessment". The assessment had never been mentioned;
Day 1 of `catchup_messages.md` is dead code for Catch Up. Real thread:

```
2026-11-09 12:55 OUT  Congrats on your 2 year anniversary at HCLTech!
2026-11-12 07:28 OUT  Hey Pooja, hope the work anniversary was great. Didn't hear back on the assessment...
2026-11-12 07:33 IN   What assessment?
                    (deal closed, no reply)
```

### 2.3 The funnel step was not wired anywhere

Campaign objective text says the quiz at `goalsgap.in` is mandatory before
booking. Before this change, `grep -ri "goalsgap|quiz" linkedin/` returned **0
hits**. Campaign 5 also had `booking_link = ''` (so the one section that carries
the link rendered empty) and empty `product_docs`.

### 2.4 The copy was not production text

`catchup_messages.md` contained `[insert common problem, e.g. ...]`,
`[insert specific financial area, e.g., tax strategy]`, `[Title]`, and
fabricated statistics ("80% of people..."). One message containing
`[insert common problem` was sent to a live lead. Three event types
(`Catch Up`, `Catch Up Event`, one more) matched no `##` heading and silently
produced zero nudges.

### 2.5 The discovery prompt forbade the ask

`linkedin/templates/prompts/follow_up_agent.j2` said "Discovery (default) …
without mentioning our product", "Listen more than you talk", and "Ask about
their work, not your product". There was no turn budget and no mandatory ask,
so the agent interviewed indefinitely.

---

## 3. Changes made

### `linkedin/tasks/sequence.py`

- Reply branch now calls `hand_off_to_agent(deal)` instead of closing the Deal.
  It writes `profile_summary["seq_handoff_at"]` and enqueues one `follow_up`.
- New public helpers: `HANDOFF_KEY`, `is_handed_off(deal)`, `hand_off_to_agent(deal, *, delay_seconds=0)`.
- `render_message()` raises `SequenceTemplateError` when any `[placeholder]`
  survives substitution. A malformed template now fails loudly instead of
  sending junk.
- `get_sequence_messages()` falls back to a generic section (`Catch Up`,
  `General`, `Default`) for unmatched event types, and logs which one it used.

### `linkedin/tasks/follow_up.py`

- Routing changed to `is_sequence_campaign(deal.campaign) and not is_handed_off(deal)`.
  Handed-off threads run `run_follow_up_agent()`.

### `linkedin/templates/prompts/follow_up_agent.j2`

- New `## Next Step — do not drift` block: make the ask after two answered
  questions or any signal; one ask per message; never a third consecutive
  question-only message; close after two ignored asks.

### `catchup_messages.md`

- Every Day-3 block now introduces the assessment itself (no back-reference).
- Removed all bracketed placeholders and fabricated statistics from Day 14.
- Added a header note explaining that Day 1 is unused for Catch Up sends.
- Added a generic `## Catch Up` section for unnamed card types.

### `linkedin/exceptions.py`

- Added `SequenceTemplateError`.

### `linkedin/management/commands/recover_threads.py` (new)

- Finds Deals `Completed` with reason `Replied to sequence` / `Replied to catch-up`
  whose last ChatMessage is inbound; sets them `Connected`, clears the outcome,
  marks `Recovered: reply was never answered`, and queues one agent turn each at
  90-second spacing. Supports `--dry-run`, `--limit`, `--campaign`.

### Data changes (campaign 5)

Set on the live row:

- `booking_link = https://www.goalsgap.in`
- `product_docs` = retirement-planning description naming the 15-question assessment.
- `campaign_objective` = reply first, then ask for the quiz; consultation after the quiz.

### Tests

- `tests/test_sequence_campaign.py`: reply now asserts `Connected` + `seq_handoff_at`
  + pending follow-up; added placeholder-rejection and generic-fallback tests;
  added an end-to-end routing test proving a handed-off thread calls the agent.
- `tests/test_catchup.py`: unknown event now asserts the generic section;
  first nudge asserts the assessment is introduced; reply asserts handoff.

### Docs

- `CLAUDE.md` and `ARCHITECTURE.md` updated for handoff, template guard,
  generic fallback, and `recover_threads`.

---

## 4. What was executed against the live database

```
.venv/bin/python manage.py recover_threads --dry-run   # 74 threads listed
.venv/bin/python manage.py recover_threads             # Re-opened 74 thread(s)
```

Post-run state, verified by query:

- 74 Deals `Connected`, reason `Recovered: reply was never answered`.
- 143 pending campaign-5 follow-ups (69 pre-existing + 74 recovered); first due
  2026-11-27 12:41 UTC, last 2026-12-06.
- Queue total: 402 pending, 0 running, 0 overdue.

No messages had been sent as of this writing — the daemon is not running.
Nothing goes out until `make run` or `make up`.

---

## 5. Verification performed

- `pytest --ignore=tests/browser`: 308 passed.
- `pytest tests/test_catchup.py tests/test_sequence_campaign.py`: 62 passed.
- `pytest tests/browser/test_connect_selectors.py`: 1 failed —
  `Page.set_content` 30s timeout on the `prachi-pandey-1b4aa0252.html` fixture.
  Browser code untouched; environmental.
- `recover_threads --dry-run`: exactly 74 threads.
- Queue after run: 402 pending, 0 overdue.

---

## 6. What is NOT verified

- The agent's real-world reply quality. The prompt change is untested against a
  live lead reply; the first real sends will be the test.
- Any improvement in meetings or quiz completions. No baseline existed and no
  A/B split was set up; the next 74 sends are effectively the pilot.
- The new Day-3 copy is authored by the assistant, not by the account owner.
- Conversion is not guaranteed by fixing mechanics. Offer/audience fit is a
  separate question.

---

## 7. How to hold this work accountable

Every claim above is falsifiable with a command. Run these from the repo root.

### 7.1 Audit the changes themselves

```bash
git diff --stat
git diff linkedin/tasks/sequence.py linkedin/tasks/follow_up.py
grep -n "hand_off_to_agent\|is_handed_off\|SequenceTemplateError" linkedin/tasks/sequence.py linkedin/tasks/follow_up.py
grep -n "Next Step" linkedin/templates/prompts/follow_up_agent.j2
```

### 7.2 Audit the live effects

Recovered threads answered (target: 40 of 74 by 2026-12-01):

```bash
.venv/bin/python manage.py shell -c "from crm.models import Deal; from chat.models import ChatMessage; from django.utils import timezone; ids=list(Deal.objects.filter(reason='Recovered: reply was never answered').values_list('lead_id',flat=True)); cutoff=timezone.make_aware(__import__('datetime').datetime(2026,11,27,18,30)); print(ChatMessage.objects.filter(object_id__in=ids,is_outgoing=True,creation_date__gte=cutoff).values('object_id').distinct().count())"
```

No new thread may be closed on a reply (must stay 0):

```bash
.venv/bin/python manage.py shell -c "from crm.models import Deal; print(Deal.objects.filter(reason__startswith='Replied to',update_date__date__gte='2026-11-28').count())"
```

No placeholder may reach a lead (must stay 0):

```bash
.venv/bin/python manage.py shell -c "from chat.models import ChatMessage; from django.utils import timezone; cutoff=timezone.make_aware(__import__('datetime').datetime(2026,11,27,18,30)); print(ChatMessage.objects.filter(is_outgoing=True,content__contains='[',creation_date__gte=cutoff).count())"
```

Quiz link actually sent (target: 20+ by 2026-12-04):

```bash
.venv/bin/python manage.py shell -c "from chat.models import ChatMessage; from django.utils import timezone; cutoff=timezone.make_aware(__import__('datetime').datetime(2026,11,27,18,30)); print(ChatMessage.objects.filter(is_outgoing=True,content__icontains='goalsgap',creation_date__gte=cutoff).count())"
```

First conversion (target: 1+ by 2026-12-15):

```bash
.venv/bin/python manage.py shell -c "from crm.models import Deal; print(Deal.objects.filter(outcome='converted').count())"
```

Queue health (must show 0 overdue):

```bash
make worklog && sed -n '/Queue snapshot/,+4p' docs/$(date +%F)-work-log.md
```

### 7.3 Success gates

- **2026-12-01** — 40+ of the 74 recovered threads have an outbound reply after
  2026-11-27 18:30. If not: check `Task` state for those 74 and the daily quota,
  then `handle_follow_up` logging. The handoff path is the suspect.
- **2026-12-04** — 20+ outgoing messages contain `goalsgap`. If not, the prompt is
  still not asking; re-read the Next Step block and the campaign objective.
- **2026-12-08** — Zero `Replied to …` closures and zero `[` messages after
  deployment. If not, a regression landed in `sequence.py` or `render_message`;
  the tests in section 3 cover both.
- **2026-12-15** — At least one `converted` deal. If not, copy is not the
  bottleneck. Re-evaluate offer, audience, and the quiz-before-call gate before
  editing more prompt text.

### 7.4 Rollback

Code (revert one commit with `git revert cf293ec`, or both with `git revert 6dfe459 cf293ec`):

```bash
git checkout -- linkedin/tasks/sequence.py linkedin/tasks/follow_up.py \
  linkedin/exceptions.py linkedin/templates/prompts/follow_up_agent.j2 \
  catchup_messages.md tests/test_catchup.py tests/test_sequence_campaign.py \
  CLAUDE.md ARCHITECTURE.md
rm linkedin/management/commands/recover_threads.py
```

Data (undo the recovery pass — 74 threads and their queued turns):

```bash
.venv/bin/python manage.py shell -c "from crm.models import Deal; from linkedin.models import Task; qs=Deal.objects.filter(reason='Recovered: reply was never answered'); pubs=list(qs.values_list('lead__public_identifier',flat=True)); Task.objects.filter(task_type='follow_up',status='pending',payload__campaign_id=5,payload__public_id__in=pubs).delete(); qs.update(state='Completed',outcome='unknown',reason='Replied to sequence'); print('reverted',len(pubs))"
```

Campaign 5 fields:

```bash
.venv/bin/python manage.py shell -c "from linkedin.models import Campaign; c=Campaign.objects.get(pk=5); c.product_docs=''; c.campaign_objective='Automated catch up follow ups.'; c.booking_link=''; c.save(update_fields=['product_docs','campaign_objective','booking_link']); print('reverted campaign 5')"
```

Note: messages already sent cannot be unsent. Rollback stops future sends only.

---

## 8. Open items

- Committed as `cf293ec`. `git show --stat cf293ec` is the audit trail.
- The daemon must be started (`make run` / `make up`) for the 74 queued turns to
  fire. Today's message budget (120) already has 65 used, so roughly 55 go
  tonight and the rest tomorrow; the handler re-enqueues when over quota.
- The recovered batch will consume most of one day's message budget. If the
  discovery campaign must keep sending, lower the campaign-5 share first.