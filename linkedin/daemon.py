# linkedin/daemon.py
from __future__ import annotations

import logging
import random
import time
from datetime import timedelta
from zoneinfo import ZoneInfo

from django.utils import timezone
from pydantic_ai.exceptions import ModelHTTPError

from termcolor import colored

from linkedin.conf import (
    ACTIVE_END_HOUR,
    ACTIVE_START_HOUR,
    ACTIVE_TIMEZONE,
    CAMPAIGN_CONFIG,
    CATCHUP_PREFLIGHT_DELAY_SECONDS,
    DAEMON_MAX_RUNTIME_HOURS,
    ENABLE_ACTIVE_HOURS,
    REST_DAYS,
)
from linkedin.browser.session import is_page_crash_error
from linkedin.diagnostics import failure_diagnostics
from linkedin.exceptions import AuthenticationError, LoginFailedError
from linkedin.ml.qualifier import BayesianQualifier
from linkedin.models import Task
from linkedin.tasks.catchup import (
    get_catchup_campaign,
    handle_catchup_scan,
    handle_send_catchup,
)
from linkedin.tasks.check_pending import handle_check_pending
from linkedin.tasks.connect import handle_connect
from linkedin.tasks.follow_up import handle_follow_up
from linkedin.tasks.intro import handle_send_intro
from linkedin.tasks.sequence import is_sequence_campaign

logger = logging.getLogger(__name__)

_HANDLERS = {
    Task.TaskType.CONNECT: handle_connect,
    Task.TaskType.CHECK_PENDING: handle_check_pending,
    Task.TaskType.FOLLOW_UP: handle_follow_up,
    Task.TaskType.SEND_INTRO: handle_send_intro,
    Task.TaskType.CATCHUP_SCAN: handle_catchup_scan,
    Task.TaskType.SEND_CATCHUP: handle_send_catchup,
}

HEARTBEAT_INTERVAL = 300  # 5 minutes
HEARTBEAT_SLICE = 60      # wake every minute during long sleeps

# Stop the daemon if the exact same task error (type + message) happens more
# than this many times in a row.
REPEATED_ERROR_LIMIT = 3


class _RepeatedErrorTracker:
    """Count consecutive occurrences of the same task error."""

    def __init__(self, limit: int = REPEATED_ERROR_LIMIT):
        self.limit = limit
        self._signature: str | None = None
        self.count = 0

    def record(self, exc: BaseException) -> int:
        signature = f"{type(exc).__name__}: {exc}"
        if signature == self._signature:
            self.count += 1
        else:
            self._signature = signature
            self.count = 1
        return self.count

    def exceeded(self) -> bool:
        return self.count > self.limit

    def reset(self) -> None:
        self._signature = None
        self.count = 0


def stop_daemon(reason: str, *, error: BaseException | None = None, task=None) -> None:
    """Log a clear stop reason and persist a report for later debugging."""
    from linkedin.diagnostics import write_daemon_stop_report

    detail = reason
    if error is not None:
        detail = f"{detail}: {type(error).__name__}: {error}"
    if task is not None:
        detail = f"{detail} (task {task})"

    headline = colored(f"Daemon stopped — {detail}", "red", attrs=["bold"])
    if error is not None:
        logger.exception(headline)
    else:
        logger.error(headline)

    try:
        path = write_daemon_stop_report(detail, error=error, task=task)
        logger.error("Daemon stop report saved → %s", path)
    except Exception as report_exc:
        logger.debug("Could not write daemon stop report: %s", report_exc)


# ── Cloud promo ──────────────────────────────────────────────────────

_CLOUD_MESSAGES = [
    "Tired of keeping your laptop open? Run your pipeline in the cloud for $49/mo",
    "You already trust the engine. Now let it run without you babysitting your laptop",
    "The AI gets smarter with every lead. Let it run 24/7 on Cloud instead of only when your laptop is open",
    "Miss a day and the pipeline stalls — follow-ups go cold, new candidates don't get discovered. Cloud keeps it running",
    "The tool got good enough that running it locally became a job. Cloud fixes that",
    "\u2601  OpenOutreach Cloud: same AI, same code, zero ops. One command and you're live",
    "\U0001f9e0 Your AI sales team, running in the cloud. $49/mo",
    "Smart founders shouldn't be acting like robots. Let the AI handle outreach while you build your product",
    "Your leads are compounding. Your laptop shouldn't be the bottleneck",
    "\u26a1 Competitors charge $50-100/mo for template bots. Cloud gives you autonomous AI discovery for $49/mo",
    "Other tools need you to build or buy contact lists. OpenOutreach discovers leads autonomously — describe your market and the AI does the rest",
    "Expandi and Waalaxy send templates. OpenOutreach's AI agent reads conversation history and writes personalized follow-ups",
    "Running Docker + VPN yourself? Cloud handles everything — dedicated server, VPN included",
    "Self-hosted setup: 30-60 min. Cloud setup: ~1 min. Same AI, same results",
    "The server costs ~$18/mo. The VPN costs ~$6/mo. You're paying $25/mo for managed ops — if your time is worth more, Cloud pays for itself",
    "Your data never leaves your machine. Cloud is just a disposable execution layer. $49/mo, cancel anytime",
    "mTLS encryption between your machine and the server. The control plane never sees your data",
    "100% open source. Inspect every line of code on GitHub. Cloud runs the exact same codebase — no black box, no lock-in",
    "Switch between self-hosted and Cloud with one command. Download your db.sqlite3 anytime — zero lock-in",
    "No annual commitment. No usage caps. No feature gating. $49/mo, cancel anytime",
    "openoutreach logs — stream live output from your cloud instance. Watch every lead, every message, every decision in real time",
    "openoutreach down saves your DB locally and destroys the server. No orphaned servers, no forgotten bills",
]

_CLOUD_COLORS = ["cyan", "green", "yellow", "magenta"]

_CLOUD_CTAS = [
    "curl -fsSL https://openoutreach.app/install | sh",
    "curl -fsSL https://openoutreach.app/install | sh && openoutreach signup",
    "https://openoutreach.app",
]


class _CloudPromoRotator:
    """Logs a Cloud promo message at most once every *interval* seconds."""

    def __init__(self, interval: float = 120):
        self._interval = interval
        self._last = 0.0

    def maybe_log(self):
        now = time.monotonic()
        if now - self._last < self._interval:
            return
        self._last = now
        msg = random.choice(_CLOUD_MESSAGES)
        color = random.choice(_CLOUD_COLORS)
        cta = random.choice(_CLOUD_CTAS)
        logger.info(
            colored(msg + " \u2192 ", color, attrs=["bold"])
            + colored(cta, "white", attrs=["bold"]),
        )


# ── Heartbeat ────────────────────────────────────────────────────────


class Heartbeat:
    """Logs an ``alive — <context>`` line at most once every *interval* seconds.

    The first call won't log (``_last`` starts at now) — quiet gaps begin
    counting from daemon start, not the Unix epoch.
    """

    def __init__(self, interval: float = HEARTBEAT_INTERVAL):
        self._interval = interval
        self._last = time.monotonic()

    def maybe_log(self, context: str) -> None:
        now = time.monotonic()
        if now - self._last < self._interval:
            return
        self._last = now
        logger.info(colored("alive", "cyan") + " — %s", context)


def sleep_with_heartbeat(seconds: float, heartbeat: Heartbeat, context: str) -> None:
    """``time.sleep(seconds)`` that wakes every ``HEARTBEAT_SLICE`` seconds to
    let *heartbeat* fire. Use for any idle sleep longer than the heartbeat
    interval so the daemon never goes silent for more than 5 minutes.
    """
    end = time.monotonic() + seconds
    while True:
        remaining = end - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(HEARTBEAT_SLICE, remaining))
        heartbeat.maybe_log(context)


# ── Runtime limit ────────────────────────────────────────────────────


class RuntimeLimit:
    """Wall-clock budget for one daemon process, anchored to ``run_daemon``.

    The loop refuses to claim a task once the budget is spent, and every
    idle sleep is clamped to what is left, so the process cannot overshoot
    by waiting. ``hours=None`` means run until interrupted.
    """

    def __init__(self, hours: float | None, clock=time.monotonic):
        self._clock = clock
        self._deadline = None if hours is None else clock() + hours * 3600

    def remaining(self) -> float:
        if self._deadline is None:
            return float("inf")
        return max(self._deadline - self._clock(), 0.0)

    def expired(self) -> bool:
        return self.remaining() <= 0.0

    def clamp(self, seconds: float) -> float:
        return max(min(seconds, self.remaining()), 0.0)


# ── Human-rhythm pacing ──────────────────────────────────────────────


class _HumanRhythmBreak:
    """Wall-clock burst timer that injects a random break between bursts.

    Call ``reset()`` after idle sleeps (active-hours pause, waiting for
    the next scheduled task) so the burst timer tracks real work, not
    wall-clock. Call ``maybe_break()`` after each successful task —
    it sleeps a random break duration when the current burst is done.
    """

    def __init__(self, heartbeat: Heartbeat):
        self._heartbeat = heartbeat
        self._new_burst()

    def _new_burst(self):
        self._burst_start = time.monotonic()
        self._burst_duration = random.uniform(
            CAMPAIGN_CONFIG["burst_min_seconds"],
            CAMPAIGN_CONFIG["burst_max_seconds"],
        )

    def reset(self):
        """Start a fresh burst without taking a break. Use after idle gaps."""
        self._new_burst()

    def maybe_break(self, max_seconds: float | None = None):
        """Sleep a random break and start a new burst if the current one is done.

        ``max_seconds`` caps the break so it cannot overrun the daemon's
        remaining runtime budget.
        """
        if time.monotonic() - self._burst_start < self._burst_duration:
            return
        break_seconds = random.uniform(
            CAMPAIGN_CONFIG["break_min_seconds"],
            CAMPAIGN_CONFIG["break_max_seconds"],
        )
        if max_seconds is not None:
            break_seconds = min(break_seconds, max_seconds)
        if break_seconds <= 0:
            return
        logger.info("Taking a %dm break", int(break_seconds // 60))
        sleep_with_heartbeat(
            break_seconds,
            self._heartbeat,
            f"on break, {int(break_seconds // 60)}m total",
        )
        self._new_burst()


def _build_qualifiers(campaigns, cfg):
    """Create a Bayesian qualifier for every campaign, keyed by campaign PK."""
    from crm.models import Lead

    qualifiers: dict[int, BayesianQualifier] = {}
    for campaign in campaigns:
        if is_sequence_campaign(campaign):
            continue
        q = BayesianQualifier(
            seed=42,
            n_mc_samples=cfg["qualification_n_mc_samples"],
            campaign=campaign,
        )
        X, y = Lead.get_labeled_arrays(campaign)
        if len(X) > 0:
            q.warm_start(X, y)
            logger.info(
                colored("GP qualifier warm-started", "cyan")
                + " on %d labelled samples (%d positive, %d negative)"
                + " for campaign %s",
                len(y), int((y == 1).sum()), int((y == 0).sum()), campaign,
            )
        qualifiers[campaign.pk] = q

    return qualifiers


# ------------------------------------------------------------------
# Active-hours schedule guard
# ------------------------------------------------------------------


def seconds_until_active() -> float:
    """Return seconds to wait before the next active window, or 0 if active now."""
    if not ENABLE_ACTIVE_HOURS:
        return 0.0
    tz = ZoneInfo(ACTIVE_TIMEZONE)
    now = timezone.localtime(timezone=tz)

    if now.weekday() not in REST_DAYS and ACTIVE_START_HOUR <= now.hour < ACTIVE_END_HOUR:
        return 0.0

    # Find the next active start: try today first, then subsequent days
    candidate = timezone.make_aware(
        now.replace(hour=ACTIVE_START_HOUR, minute=0, second=0, microsecond=0, tzinfo=None),
        timezone=tz,
    )
    if candidate <= now:
        candidate += timedelta(days=1)
    while candidate.weekday() in REST_DAYS:
        candidate += timedelta(days=1)
    return (candidate - now).total_seconds()


# ------------------------------------------------------------------
# Task queue worker
# ------------------------------------------------------------------


def _run_catchup_preflight(session) -> None:
    """Run today's Catch Up scan now, before the queue, so the backlog is known first.

    The queue can hold hundreds of overdue follow-ups; relying on scheduled_at
    order would let them run before the scan. Claiming the scan directly here
    makes "identify catchups first" a guarantee even after a daemon restart.
    """
    task = (
        Task.objects.filter(
            task_type=Task.TaskType.CATCHUP_SCAN,
            status=Task.Status.PENDING,
        )
        .order_by("-scheduled_at")
        .first()
    )
    if task is None:
        return

    task.mark_running()
    try:
        with failure_diagnostics(session):
            handle_catchup_scan(task, session, {})
    except LoginFailedError:
        task.mark_failed()
        raise
    except Exception as exc:
        if is_page_crash_error(exc):
            session.mark_page_crashed()
        task.mark_failed()
        logger.exception("Catch Up preflight scan failed")
        return
    task.mark_completed()


def log_run_summary(session) -> None:
    """Log the day's connect and Catch Up outcome (audit, no state change)."""
    from linkedin.models import ActionLog, DraftedCatchUp

    day_start = timezone.now().replace(hour=0, minute=0, second=0, microsecond=0)
    connects = ActionLog.objects.filter(
        action_type=ActionLog.ActionType.CONNECT,
        created_at__gte=day_start,
    ).count()
    quota = session.linkedin_profile.connect_daily_limit
    cards = DraftedCatchUp.objects.filter(created_at__gte=day_start).count()
    sent = DraftedCatchUp.objects.filter(sent_at__gte=day_start).count()

    logger.info(
        colored("Run summary", "cyan", attrs=["bold"])
        + " — connects %d/%s (daily target); Catch Up %d card(s), %d sent",
        connects, quota if quota is not None else "∞", cards, sent,
    )
    if quota is not None and connects < quota:
        logger.warning(
            "Connect target missed: %d/%s — investigate candidate supply and "
            "window timing",
            connects, quota,
        )


def run_daemon(session):
    from linkedin.models import Campaign
    from linkedin.tasks import scheduler

    from linkedin.logging import set_runtime_countdown

    cfg = CAMPAIGN_CONFIG
    runtime = RuntimeLimit(DAEMON_MAX_RUNTIME_HOURS)
    remaining = runtime.remaining()
    set_runtime_countdown(
        None if remaining == float("inf") else remaining,
    )

    # Clear opt-outs first: scan stored inbound messages so no catch-up,
    # connect, or sequence task can contact a lead who already asked not to be
    # contacted. Idempotent, so it is safe on every daemon start.
    from linkedin.optout import scan_messages_for_optouts

    matched, applied = scan_messages_for_optouts(apply=True)
    if matched:
        logger.info(
            "Opt-out sweep — %d message(s) matched, %d new opt-out(s)",
            matched, applied,
        )

    # Catch Up takes the first slot: the daily scan runs before the connect
    # batch so the day's backlog is known before connect volume is decided.
    scheduler.seed_catchup_scan()
    scheduler.align_pending_catchup_scans()
    scanned = scheduler.catchup_scan_ran_today()
    if not scanned:
        try:
            _run_catchup_preflight(session)
        except LoginFailedError as exc:
            stop_daemon("login failed during Catch Up preflight", error=exc)
            return
        scanned = scheduler.catchup_scan_ran_today()

    # Open today's connect window once per UTC day. A restart inside the
    # window reuses the anchor; a restart after it closed re-anchors (the
    # ActionLog daily cap still bounds the batch).
    if scheduler.open_connect_window(session.linkedin_profile):
        # A pending Catch Up batch owns the first slot: hold connects until
        # its last send is due, then let the pump run the daily quota.
        delay = scheduler.seconds_until_catchup_batch_done()
        if not scanned:
            delay = max(delay, CATCHUP_PREFLIGHT_DELAY_SECONDS)
        scheduler.align_pending_connects(delay_seconds=delay)

    # Catch Up owns its own campaign; create it before qualifiers and task
    # seeding so it appears in the campaign list for logs and Admin.
    get_catchup_campaign(session)
    session.campaigns = list(Campaign.objects.filter(users=session.django_user))
    scheduler.drop_sequence_connect_tasks(session.campaigns)

    qualifiers = _build_qualifiers(session.campaigns, cfg)

    campaigns = session.campaigns
    if not campaigns:
        logger.error("No campaigns found — cannot start daemon")
        return

    logger.info(
        colored("Daemon started", "green", attrs=["bold"])
        + " — %d campaigns, task queue worker",
        len(campaigns),
    )
    if DAEMON_MAX_RUNTIME_HOURS is not None:
        logger.info(
            colored("Runtime limit", "yellow") + " — daemon stops after %.1fh",
            DAEMON_MAX_RUNTIME_HOURS,
        )

    cloud_promo = _CloudPromoRotator(interval=60)
    heartbeat = Heartbeat()
    rhythm = _HumanRhythmBreak(heartbeat)
    repeated_errors = _RepeatedErrorTracker()

    # Single-threaded: one task at a time, no concurrent enqueuing,
    # so sleeping until the next scheduled_at is safe.
    while True:
        if runtime.expired():
            log_run_summary(session)
            logger.info(
                colored("Runtime limit reached", "yellow", attrs=["bold"])
                + " — stopping daemon",
            )
            return

        pause = seconds_until_active()
        if pause > 0:
            h, m = int(pause // 3600), int(pause % 3600 // 60)
            logger.info("Outside active hours — sleeping %dh%02dm", h, m)
            sleep_with_heartbeat(
                runtime.clamp(pause), heartbeat,
                f"outside active hours, {h}h{m:02d}m left",
            )
            rhythm.reset()
            continue

        task = Task.objects.claim_next()
        if task is None:
            # Nothing ready — reconcile the queue from CRM state. Any deal
            # stuck without a pending task (e.g. because a prior handler
            # crashed) gets a fresh task here; this is the retry mechanism.
            from linkedin.tasks.scheduler import reconcile
            reconcile(session)

            wait = Task.objects.seconds_to_next()
            if wait is None:
                logger.info("Queue empty after reconcile — sleeping 1h")
                sleep_with_heartbeat(
                    runtime.clamp(3600), heartbeat, "queue empty",
                )
                rhythm.reset()
                continue
            if wait > 0:
                h, m = int(wait // 3600), int(wait % 3600 // 60)
                logger.info("Next task in %dh%02dm — sleeping", h, m)
                sleep_with_heartbeat(
                    runtime.clamp(wait), heartbeat, f"next task in {h}h{m:02d}m",
                )
                rhythm.reset()
            continue

        campaign_id = task.payload.get("campaign_id")
        if campaign_id:
            campaign = Campaign.objects.filter(pk=campaign_id).first()
            if not campaign:
                logger.error("Campaign %s not found", campaign_id)
                task.mark_failed()
                continue
            session.campaign = campaign
        elif task.task_type not in (
            Task.TaskType.CATCHUP_SCAN,
            Task.TaskType.SEND_CATCHUP,
        ):
            logger.error("Task %s has no campaign_id", task)
            task.mark_failed()
            continue

        task.mark_running()

        handler = _HANDLERS.get(task.task_type)
        if handler is None:
            logger.error("Unknown task type: %s", task.task_type)
            task.mark_failed()
            continue

        try:
            with failure_diagnostics(session):
                handler(task, session, qualifiers)
        except AuthenticationError as exc:
            logger.warning("Session expired during %s — re-authenticating", task)
            try:
                session.reauthenticate()
            except Exception as reauth_exc:
                task.mark_failed()
                stop_daemon("re-authentication failed", error=reauth_exc, task=task)
                return
            # Re-authenticated cleanly; mark this task FAILED so reconcile
            # retries it against the fresh session.
            task.mark_failed()
            repeats = repeated_errors.record(exc)
            if repeated_errors.exceeded():
                stop_daemon(
                    f"same error persisted {repeats} times (limit {repeated_errors.limit})",
                    error=exc, task=task,
                )
                return
            continue
        except ModelHTTPError as e:
            task.mark_failed()
            stop_daemon(
                "LLM API error — check llm_provider, ai_model, llm_api_key, "
                "and llm_api_base in Admin → Site Configuration",
                error=e, task=task,
            )
            return
        except LoginFailedError as exc:
            task.mark_failed()
            stop_daemon("login failed", error=exc, task=task)
            return
        except Exception as exc:
            if is_page_crash_error(exc):
                session.mark_page_crashed()
            task.mark_failed()
            repeats = repeated_errors.record(exc)
            if repeated_errors.exceeded():
                stop_daemon(
                    f"same error persisted {repeats} times (limit {repeated_errors.limit})",
                    error=exc, task=task,
                )
                return
            logger.exception(
                "Task %s failed (same error %d/%d)",
                task, repeats, repeated_errors.limit,
            )
            continue

        task.mark_completed()
        repeated_errors.reset()
        cloud_promo.maybe_log()
        rhythm.maybe_break(runtime.remaining())