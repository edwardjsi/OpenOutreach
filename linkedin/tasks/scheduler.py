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

from django.utils import timezone

from linkedin.conf import (
    CAMPAIGN_CONFIG,
    CATCHUP_SCAN_DELAY_SECONDS,
    CONNECT_WINDOW_HOURS,
    CONNECT_WINDOW_JITTER,
    CONNECT_WINDOW_MIN_INTERVAL_SECONDS,
)
from linkedin.enums import ProfileState
from linkedin.models import Task

logger = logging.getLogger(__name__)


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


def connect_delay_seconds(
    remaining_quota: int,
    now: datetime.datetime | None = None,
) -> float:
    """Evenly space the remaining quota over the rest of the window."""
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
) -> int:
    """Pull pending connect tasks forward to the current window.

    Called once at daemon start. Tasks left over from a previous process may
    be scheduled hours or days ahead; the new process owns the window now.
    """
    now = now or timezone.now()
    anchor = _anchor(now)
    target = max(now, anchor)
    return Task.objects.filter(
        task_type=Task.TaskType.CONNECT,
        status=Task.Status.PENDING,
    ).update(scheduled_at=target)


def catchup_scan_delay_seconds(
    now: datetime.datetime | None = None,
) -> float:
    """Seconds until the daily Catch Up scan (just after the connect window)."""
    now = now or timezone.now()
    anchor = _anchor(now)
    target = _window_end(anchor) + timedelta(seconds=CATCHUP_SCAN_DELAY_SECONDS)
    while target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def align_pending_catchup_scans(
    now: datetime.datetime | None = None,
) -> int:
    """Move a leftover scan task to this process's post-window slot."""
    now = now or timezone.now()
    target = now + timedelta(seconds=catchup_scan_delay_seconds(now))
    return Task.objects.filter(
        task_type=Task.TaskType.CATCHUP_SCAN,
        status=Task.Status.PENDING,
    ).update(scheduled_at=target)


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


def drop_catchup_connect_tasks(campaigns) -> int:
    """Delete pending connect tasks for the Catch Up campaign.

    Catch Up skips qualification and connection requests entirely; a leftover
    connect task would otherwise reach ``find_candidate()`` without a qualifier.
    """
    from linkedin.tasks.catchup import is_catchup_campaign

    deleted = 0
    for campaign in campaigns:
        if not is_catchup_campaign(campaign):
            continue
        deleted += Task.objects.filter(
            task_type=Task.TaskType.CONNECT,
            status=Task.Status.PENDING,
            payload__campaign_id=campaign.pk,
        ).delete()[0]
    return deleted


def _seed_connect_tasks(session) -> None:
    """Ensure every regular campaign has a pending connect task."""
    from linkedin.tasks.catchup import is_catchup_campaign

    for campaign in session.campaigns:
        if is_catchup_campaign(campaign):
            continue
        enqueue_connect(campaign.pk, delay_seconds=0)


def _seed_deal_tasks(session) -> None:
    """Ensure every active Deal has the task its state implies.

    Iterates PENDING and CONNECTED deals once per campaign, letting
    ``on_deal_state_entered`` decide what to enqueue (with dedup).
    """
    from crm.models import Deal

    active_states = (ProfileState.PENDING, ProfileState.CONNECTED)
    for campaign in session.campaigns:
        deals = Deal.objects.filter(
            state__in=active_states,
            campaign=campaign,
        ).select_related("lead")
        for deal in deals:
            on_deal_state_entered(deal)


def _seed_catchup_scan() -> None:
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


def reconcile(session) -> None:
    """Reconcile the Task queue with CRM state.

    Runs on daemon startup and when the queue drains. This is the safety
    net that re-creates tasks for deals whose handlers crashed (leaving a
    FAILED task with no successor).
    """
    _recover_stale_running_tasks()
    _seed_connect_tasks(session)
    _seed_deal_tasks(session)
    _seed_catchup_scan()

    pending_count = Task.objects.pending().count()
    logger.info("Task queue reconciled: %d pending tasks", pending_count)