# linkedin/tasks/scheduler.py
"""Single source of truth for Task row creation.

The daemon's task queue is a reflection of CRM state. Handlers execute
work; this module decides *what task row should exist next* and makes it
so. No other module creates Task rows.

Three layers:

1. **Low-level enqueue** — ``enqueue_connect``, ``enqueue_check_pending``,
   ``enqueue_follow_up``. Insert a PENDING Task row, deduplicating against
   existing PENDING rows with the same key. Called for in-state
   continuations (connect loop, follow-up retries, rate-limit waits).

2. **State-transition hook** — ``on_deal_state_entered(deal)``. Called by
   ``set_profile_state`` after a Deal is saved. Looks at the new state and
   enqueues the appropriate next task, if any. This is what makes the
   pipeline move without handlers calling enqueue themselves.

3. **Reconcile** — ``reconcile(session)``. Walks CRM state and ensures the
   Task table reflects it: one connect task per campaign, one
   check_pending per PENDING deal, one follow_up per CONNECTED deal.
   Recovers stale RUNNING tasks. Runs on daemon startup and whenever the
   queue has no ready task — this is the retry mechanism for crashed
   handlers.
"""
from __future__ import annotations

import datetime
import logging
import random
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone

from linkedin.conf import (
    CAMPAIGN_CONFIG,
    CATCHUP_BATCH_MAX_SECONDS,
    CATCHUP_MAX_ATTEMPTS,
    CATCHUP_SCAN_DELAY_SECONDS,
    CATCHUP_SEND_MAX_INTERVAL_SECONDS,
    CATCHUP_SEND_MIN_INTERVAL_SECONDS,
    CONNECT_WINDOW_HOURS,
    CONNECT_WINDOW_JITTER,
    CONNECT_WINDOW_MIN_INTERVAL_SECONDS,
    MESSAGE_MIN_INTERVAL_SECONDS,
    MESSAGE_WINDOW_HOURS,
    MESSAGE_WINDOW_START_HOURS,
)
from linkedin.enums import ProfileState
from linkedin.models import ActionLog, Campaign, DraftedCatchUp, Task

logger = logging.getLogger(__name__)

# Claim order for tasks that are due at the same moment. Catch Up owns the
# first slot of the day, then the connect batch, then follow-ups.
TASK_PRIORITIES = {
    Task.TaskType.CATCHUP_SCAN: 50,
    Task.TaskType.SEND_CATCHUP: 40,
    Task.TaskType.CONNECT: 30,
    Task.TaskType.CHECK_PENDING: 20,
    Task.TaskType.SEND_INTRO: 10,
    Task.TaskType.FOLLOW_UP: 10,
}


def _priority_for(task_type: "Task.TaskType") -> int:
    return TASK_PRIORITIES.get(task_type, 10)


# ── Low-level enqueue ─────────────────────────────────────────────────


def _insert_task(
    task_type: "Task.TaskType",
    payload: dict,
    delay_seconds: float,
    dedup_keys: list[str] | None = None,
) -> bool:
    """Insert a PENDING Task row, skipping if a duplicate already exists.

    Duplicate = same ``task_type``, status=PENDING, and matching payload on
    ``dedup_keys`` (defaults to all payload keys). Returns True if a row
    was inserted.
    """
    filter_kwargs = {
        "task_type": task_type,
        "status": Task.Status.PENDING,
    }
    for key in (dedup_keys if dedup_keys is not None else payload):
        filter_kwargs[f"payload__{key}"] = payload[key]

    if Task.objects.filter(**filter_kwargs).exists():
        return False

    Task.objects.create(
        task_type=task_type,
        status=Task.Status.PENDING,
        priority=_priority_for(task_type),
        scheduled_at=timezone.now() + timedelta(seconds=delay_seconds),
        payload=payload,
    )
    return True


def enqueue_connect(campaign_id: int, delay_seconds: float = 10) -> None:
    """Enqueue a connect task for the given campaign."""
    _insert_task(
        task_type=Task.TaskType.CONNECT,
        payload={"campaign_id": campaign_id},
        delay_seconds=delay_seconds,
    )


def enqueue_check_pending(
    campaign_id: int,
    public_id: str,
    backoff_hours: float,
) -> float:
    """Enqueue a check_pending task with equal-jitter backoff.

    Delay is uniform over ``[backoff_hours/2, backoff_hours]``. Returns
    the chosen delay in hours (for logging).
    """
    half = backoff_hours / 2
    delay_hours = half + random.uniform(0, half)

    _insert_task(
        task_type=Task.TaskType.CHECK_PENDING,
        payload={
            "campaign_id": campaign_id,
            "public_id": public_id,
            "backoff_hours": backoff_hours,
        },
        delay_seconds=delay_hours * 3600,
        dedup_keys=["campaign_id", "public_id"],
    )
    return delay_hours


def enqueue_follow_up(
    campaign_id: int,
    public_id: str,
    delay_seconds: float = 10,
) -> None:
    """Enqueue a follow-up task for a CONNECTED profile."""
    _insert_task(
        task_type=Task.TaskType.FOLLOW_UP,
        payload={"campaign_id": campaign_id, "public_id": public_id},
        delay_seconds=delay_seconds,
        dedup_keys=["campaign_id", "public_id"],
    )


def enqueue_send_intro(campaign_id: int, delay_seconds: float = 10) -> None:
    """Enqueue the first-message pump for a sequence campaign (deduplicated)."""
    _insert_task(
        task_type=Task.TaskType.SEND_INTRO,
        payload={"campaign_id": campaign_id},
        delay_seconds=delay_seconds,
        dedup_keys=["campaign_id"],
    )


def enqueue_catchup_scan(delay_seconds: float = 0) -> None:
    """Enqueue the daily Catch Up scan (deduplicated)."""
    _insert_task(
        task_type=Task.TaskType.CATCHUP_SCAN,
        payload={},
        delay_seconds=delay_seconds,
        dedup_keys=[],
    )


def enqueue_send_catchup(draft_id: int, delay_seconds: float = 60) -> None:
    """Enqueue a send task for one captured Catch Up draft."""
    _insert_task(
        task_type=Task.TaskType.SEND_CATCHUP,
        payload={"draft_id": draft_id},
        delay_seconds=delay_seconds,
        dedup_keys=["draft_id"],
    )


# ── Connect window ────────────────────────────────────────────────────
#
# The daily connect batch is anchored to daemon start (`make up` /
# `manage.py rundaemon`): the first connect fires immediately, then the
# remaining quota is spread evenly across CONNECT_WINDOW_HOURS. Once the
# quota or the window is spent, the next batch opens at the same anchor
# time tomorrow. The anchor is process-local on purpose — restarting the
# daemon starts a fresh window.

_connect_window_anchor: datetime.datetime | None = None


def set_connect_window_anchor(
    when: datetime.datetime | None = None,
) -> datetime.datetime:
    """Anchor today's connect window to daemon start."""
    global _connect_window_anchor
    _connect_window_anchor = when or timezone.now()
    return _connect_window_anchor


def open_connect_window(
    profile,
    when: datetime.datetime | None = None,
) -> bool:
    """Open the daily connect window, persisting its anchor on *profile*.

    Returns True when this process opened a fresh window; False when the
    stored anchor is from the same day and its window is still open, in which
    case the process reuses it and a restart never opens a second connect
    batch that day.

    A same-day restart *after* the window closed re-anchors to *now*. The
    hard cap is ActionLog-counted (``connect_daily_limit``), so re-opening
    the window cannot exceed the daily quota; it only stops a late start from
    losing the rest of the batch.
    """
    now = when or timezone.now()
    stored = profile.connect_window_anchor
    if stored is not None and timezone.localdate(stored) == timezone.localdate(now):
        if now < _window_end(stored):
            set_connect_window_anchor(stored)
            return False
        logger.info(
            "Connect window anchored at %s already closed — re-anchoring to %s",
            stored, now,
        )

    profile.connect_window_anchor = now
    profile.save(update_fields=["connect_window_anchor"])
    set_connect_window_anchor(now)
    return True


def reanchor_connect_window(
    profile,
    when: datetime.datetime | None = None,
) -> datetime.datetime:
    """Move today's connect window to *when*, unconditionally.

    The Catch Up scan uses this after queueing its batch: catchups own the
    first slot, so the connect quota starts when the send batch ends instead
    of when the daemon started. The ActionLog daily cap still bounds the
    batch, so a re-anchor cannot exceed the quota.
    """
    now = when or timezone.now()
    profile.connect_window_anchor = now
    profile.save(update_fields=["connect_window_anchor"])
    set_connect_window_anchor(now)
    logger.info("Connect window re-anchored to %s", now)
    return now


def seconds_until_catchup_batch_done(now: datetime.datetime | None = None) -> float:
    """Seconds until the last scheduled Catch Up send, plus 30s for the send."""
    now = now or timezone.now()
    last = (
        Task.objects.filter(
            task_type=Task.TaskType.SEND_CATCHUP,
            status=Task.Status.PENDING,
        )
        .order_by("-scheduled_at")
        .values_list("scheduled_at", flat=True)
        .first()
    )
    if last is None:
        return 0.0
    return max((last - now).total_seconds() + 30, 0.0)


def connect_phase_active(session) -> bool:
    """True while the daily connect batch still needs the queue.

    The queue is single-threaded. Follow-ups are deferred until the connect
    quota is spent or the window closes, which gives the requested daily
    order: catchups → connects → follow-ups.
    """
    if session.linkedin_profile.remaining_quota(ActionLog.ActionType.CONNECT) <= 0:
        return False
    if seconds_until_connect_window() > 0:
        return False
    return Task.objects.filter(
        task_type=Task.TaskType.CONNECT,
        status=Task.Status.PENDING,
    ).exists()


def _anchor(now: datetime.datetime) -> datetime.datetime:
    return _connect_window_anchor or set_connect_window_anchor(now)


def _window_end(anchor: datetime.datetime) -> datetime.datetime:
    return anchor + timedelta(hours=CONNECT_WINDOW_HOURS)


def _seconds_until_next_window(
    now: datetime.datetime,
    anchor: datetime.datetime,
) -> float:
    next_anchor = anchor
    while next_anchor <= now:
        next_anchor += timedelta(days=1)
    return (next_anchor - now).total_seconds()


def seconds_until_connect_window(
    now: datetime.datetime | None = None,
) -> float:
    """Seconds until the next window opens; 0 while the window is open."""
    now = now or timezone.now()
    anchor = _anchor(now)
    end = _window_end(anchor)
    if now < anchor:
        return (anchor - now).total_seconds()
    if now < end:
        return 0.0
    return _seconds_until_next_window(now, anchor)


def seconds_until_next_connect_window(
    now: datetime.datetime | None = None,
) -> float:
    """Seconds until tomorrow's connect window, skipping the current one."""
    now = now or timezone.now()
    return _seconds_until_next_window(now, _anchor(now))


def _message_window_start(anchor: datetime.datetime) -> datetime.datetime:
    return anchor + timedelta(hours=MESSAGE_WINDOW_START_HOURS)


def _message_window_end(anchor: datetime.datetime) -> datetime.datetime:
    return _message_window_start(anchor) + timedelta(hours=MESSAGE_WINDOW_HOURS)


def _next_message_window_start(now, anchor):
    start = _message_window_start(anchor)
    while start <= now:
        start += timedelta(days=1)
    return start


def seconds_until_message_window(now=None) -> float:
    """Seconds until the batched message window; 0 while it is open."""
    now = now or timezone.now()
    anchor = _anchor(now)
    start = _message_window_start(anchor)
    end = _message_window_end(anchor)
    if now < start:
        return (start - now).total_seconds()
    if now < end:
        return 0.0
    return (_next_message_window_start(now, anchor) - now).total_seconds()


def message_window_closed_for_today(now=None) -> bool:
    """True once this process's message hour has ended.

    ``seconds_until_message_window()`` returns a positive wait both when the
    window is still ahead today and when it is already over; this tells the two
    apart so a due follow-up can be sent today instead of slipping a day.
    """
    now = now or timezone.now()
    return now >= _message_window_end(_anchor(now))


def message_delay_seconds(remaining_quota, now=None) -> float:
    """Spread the remaining batched quota over the message window."""
    now = now or timezone.now()
    anchor = _anchor(now)
    start = _message_window_start(anchor)
    end = _message_window_end(anchor)
    if now < start:
        return (start - now).total_seconds()
    if remaining_quota <= 0 or now >= end:
        return (_next_message_window_start(now, anchor) - now).total_seconds()
    base = (end - now).total_seconds() / remaining_quota
    base = max(base, MESSAGE_MIN_INTERVAL_SECONDS)
    factor = 1 - random.uniform(0, CONNECT_WINDOW_JITTER)
    return max(MESSAGE_MIN_INTERVAL_SECONDS, base * factor)


def connect_delay_seconds(
    remaining_quota: int,
    now: datetime.datetime | None = None,
) -> float:
    """Evenly space the remaining quota over the rest of the window."""
    return _spread_delay_seconds(remaining_quota, now)


def _spread_delay_seconds(
    remaining_quota: int,
    now: datetime.datetime | None = None,
) -> float:
    now = now or timezone.now()
    anchor = _anchor(now)
    end = _window_end(anchor)
    if remaining_quota <= 0 or now >= end:
        return _seconds_until_next_window(now, anchor)
    base = (end - now).total_seconds() / remaining_quota
    base = max(base, CONNECT_WINDOW_MIN_INTERVAL_SECONDS)
    # One-sided downward jitter: every gap is at most the even share, so the
    # batch cannot drift past the window end.
    factor = 1 - random.uniform(0, CONNECT_WINDOW_JITTER)
    return max(CONNECT_WINDOW_MIN_INTERVAL_SECONDS, base * factor)


def align_pending_connects(
    now: datetime.datetime | None = None,
    delay_seconds: float = 0,
) -> int:
    """Pull pending connect tasks forward to the current window.

    Called once at daemon start. Tasks left over from a previous process may
    be scheduled hours or days ahead; the new process owns the window now.
    *delay_seconds* holds the batch back while the Catch Up scan runs.
    """
    now = now or timezone.now()
    anchor = _anchor(now)
    target = max(now, anchor) + timedelta(seconds=max(delay_seconds, 0))
    return Task.objects.filter(
        task_type=Task.TaskType.CONNECT,
        status=Task.Status.PENDING,
    ).update(scheduled_at=target)


def catchup_scan_delay_seconds(
    now: datetime.datetime | None = None,
) -> float:
    """Seconds until the next daily Catch Up scan.

    The scan normally runs at daemon start; this helper supplies the fallback
    slot just after the connect window. When today's scan already ran, skip to
    tomorrow instead of re-scanning this afternoon.
    """
    now = now or timezone.now()
    anchor = _anchor(now)
    target = _window_end(anchor) + timedelta(seconds=CATCHUP_SCAN_DELAY_SECONDS)
    while target <= now:
        target += timedelta(days=1)
    if catchup_scan_ran_today(now) and timezone.localdate(target) == timezone.localdate(now):
        target += timedelta(days=1)
    return (target - now).total_seconds()


def catchup_send_interval_seconds(count, now=None) -> float:
    """Spacing for *count* Catch Up sends so the batch finishes before connects.

    The batch is compressed on purpose: catchups own the first slot of the day
    and the connect quota must still fit afterwards. Spacing never drops below
    the one-minute floor, never exceeds the three-minute cap, and the whole
    batch is also capped at CATCHUP_BATCH_MAX_SECONDS.
    """
    now = now or timezone.now()
    if count <= 0:
        return 0.0
    available = min(
        max((_message_window_start(_anchor(now)) - now).total_seconds(), 0.0),
        CATCHUP_BATCH_MAX_SECONDS,
    )
    return max(
        CATCHUP_SEND_MIN_INTERVAL_SECONDS,
        min(available / count, CATCHUP_SEND_MAX_INTERVAL_SECONDS),
    )


def catchup_scan_ran_today(now: datetime.datetime | None = None) -> bool:
    """True when a Catch Up scan already ran today.

    RUNNING counts: the scan handler enqueues its successor while its own row
    is still RUNNING, before ``mark_completed`` fires.
    """
    now = now or timezone.now()
    day_start = timezone.localtime(now).replace(
        hour=0, minute=0, second=0, microsecond=0,
    )
    return Task.objects.filter(
        task_type=Task.TaskType.CATCHUP_SCAN,
    ).filter(
        Q(status=Task.Status.COMPLETED, completed_at__gte=day_start)
        | Q(status=Task.Status.RUNNING, started_at__gte=day_start)
    ).exists()


def align_pending_catchup_scans(
    now: datetime.datetime | None = None,
) -> int:
    """Move a leftover scan task to this process's startup slot.

    The scan runs before connects so the day's Catch Up backlog is known
    first. Skipped when a scan already ran today: the daily pass must not
    repeat just because the daemon was restarted.
    """
    now = now or timezone.now()
    if catchup_scan_ran_today(now):
        return 0
    return Task.objects.filter(
        task_type=Task.TaskType.CATCHUP_SCAN,
        status=Task.Status.PENDING,
    ).update(scheduled_at=now)


# ── State-transition hook ─────────────────────────────────────────────


def on_deal_state_entered(deal) -> None:
    """Enqueue the task implied by the Deal's current state, if any.

    Called by ``set_profile_state`` after the Deal row is saved. Idempotent:
    relies on enqueue dedup so repeated calls produce at most one pending
    task per (campaign, public_id).
    """
    state = ProfileState(deal.state)
    campaign_id = deal.campaign_id
    public_id = deal.lead.public_identifier

    if not public_id:
        return

    if state == ProfileState.PENDING:
        backoff = deal.backoff_hours or CAMPAIGN_CONFIG["check_pending_recheck_after_hours"]
        enqueue_check_pending(campaign_id, public_id, backoff_hours=backoff)
    elif state == ProfileState.READY_TO_MESSAGE:
        enqueue_send_intro(campaign_id)
    elif state == ProfileState.CONNECTED:
        enqueue_follow_up(campaign_id, public_id)
    # Other states (QUALIFIED, READY_TO_CONNECT, COMPLETED, FAILED) have
    # no implied deal-level task — handled by the connect loop or terminal.


# ── Reconciliation ────────────────────────────────────────────────────


def _recover_stale_running_tasks() -> int:
    """Reset RUNNING tasks to PENDING. RUNNING rows can only linger if the
    daemon crashed mid-task, so they are always stale at reconcile time."""
    count = Task.objects.filter(status=Task.Status.RUNNING).update(
        status=Task.Status.PENDING,
    )
    if count:
        logger.info("Recovered %d stale running tasks", count)
    return count


def drop_sequence_connect_tasks(campaigns) -> int:
    """Delete pending connect tasks for sequence campaigns.

    Sequence campaigns skip qualification and connection requests entirely;
    a leftover connect task would otherwise reach ``find_candidate()``
    without a qualifier.
    """
    deleted = 0
    for campaign in campaigns:
        if campaign.kind != Campaign.Kind.SEQUENCE:
            continue
        deleted += Task.objects.filter(
            task_type=Task.TaskType.CONNECT,
            status=Task.Status.PENDING,
            payload__campaign_id=campaign.pk,
        ).delete()[0]
    return deleted


def _seed_connect_tasks(session) -> None:
    """Ensure every regular campaign has a pending connect task.

    On a Catch Up day the task is held until the send batch finishes: the
    catchup batch owns the first slot, and a connect claim would otherwise
    slip into the gaps between sends.
    """
    delay = seconds_until_catchup_batch_done()
    for campaign in session.campaigns:
        if campaign.kind == Campaign.Kind.SEQUENCE:
            continue
        enqueue_connect(campaign.pk, delay_seconds=delay)


def _seed_deal_tasks(session) -> None:
    """Ensure every active Deal has the task its state implies.

    Iterates READY_TO_MESSAGE, PENDING, and CONNECTED deals once per
    campaign, letting ``on_deal_state_entered`` decide what to enqueue.
    """
    from crm.models import Deal

    active_states = (
        ProfileState.READY_TO_MESSAGE,
        ProfileState.PENDING,
        ProfileState.CONNECTED,
    )
    for campaign in session.campaigns:
        deals = Deal.objects.filter(
            state__in=active_states,
            campaign=campaign,
        ).select_related("lead")
        for deal in deals:
            on_deal_state_entered(deal)


def seed_catchup_scan() -> None:
    """Ensure exactly one Catch Up scan is pending."""
    from linkedin.conf import CATCHUP_ENABLED

    if not CATCHUP_ENABLED:
        return
    if Task.objects.filter(
        task_type=Task.TaskType.CATCHUP_SCAN,
        status=Task.Status.PENDING,
    ).exists():
        return
    enqueue_catchup_scan(delay_seconds=catchup_scan_delay_seconds())


def _seed_catchup_sends() -> None:
    """Re-queue PENDING Catch Up drafts whose send task went missing.

    A draft whose ``send_catchup`` task failed (auth error, crash) has no
    successor, and the next scan only picks it up while LinkedIn still shows
    the card. Reconcile re-creates the task so the draft is never orphaned.
    """
    from linkedin.conf import CATCHUP_ENABLED

    if not CATCHUP_ENABLED:
        return

    drafts = DraftedCatchUp.objects.filter(
        status=DraftedCatchUp.Status.PENDING,
        attempts__lt=CATCHUP_MAX_ATTEMPTS,
    )
    for draft in drafts:
        enqueue_send_catchup(draft.pk, delay_seconds=60)


def reconcile(session) -> None:
    """Reconcile the Task queue with CRM state.

    Runs on daemon startup and when the queue drains. This is the safety
    net that re-creates tasks for deals whose handlers crashed (leaving a
    FAILED task with no successor).
    """
    _recover_stale_running_tasks()
    _seed_connect_tasks(session)
    _seed_deal_tasks(session)
    seed_catchup_scan()
    _seed_catchup_sends()

    pending_count = Task.objects.pending().count()
    logger.info("Task queue reconciled: %d pending tasks", pending_count)