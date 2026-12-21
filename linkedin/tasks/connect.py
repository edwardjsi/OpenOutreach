# linkedin/tasks/connect.py
"""Connect task — pulls one candidate, connects, self-reschedules."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Callable

from playwright.sync_api import Error as PlaywrightError
from termcolor import colored

from linkedin.browser.session import is_page_crash_error
from linkedin.conf import (
    CAMPAIGN_CONFIG,
    CONNECT_UI_FAILURE_COOLDOWN_MINUTES,
    CONNECT_UI_FAILURE_LIMIT,
    CONNECT_UI_FAILURE_PAUSE_SECONDS,
    DIAGNOSTICS_DIR,
)
from linkedin.db.deals import (
    clear_connect_park,
    increment_connect_attempts,
    park_connect_attempt,
    set_profile_state,
)
from linkedin.db.leads import disqualify_lead
from linkedin.diagnostics import capture_failure
from linkedin.models import ActionLog
from linkedin.enums import ProfileState
from linkedin.exceptions import ProfileInaccessibleError, ReachedConnectionLimit, SkipProfile

logger = logging.getLogger(__name__)

MAX_CONNECT_ATTEMPTS = 3


@dataclass
class ConnectStrategy:
    find_candidate: Callable
    qualifier: object


def strategy_for(campaign, qualifiers):
    """Build the connect strategy for a campaign."""
    from linkedin.pipeline.pools import find_candidate

    qualifier = qualifiers.get(campaign.pk)
    return ConnectStrategy(
        find_candidate=lambda s: find_candidate(s, qualifier),
        qualifier=qualifier,
    )


def _note_ui_failure(session, campaign_id, remaining, error):
    """Back off after one browser failure; stop the batch after a streak.

    A single failure parks the lead and pauses the pump. Two consecutive
    failures across candidates mean the flow itself changed, so connects are
    disabled until the next window instead of grinding through the ready pool.
    """
    from linkedin.tasks.scheduler import (
        connect_delay_seconds,
        enqueue_connect,
        seconds_until_next_connect_window,
    )

    profile = session.linkedin_profile
    failures = profile.note_connect_ui_failure()

    if failures < CONNECT_UI_FAILURE_LIMIT:
        logger.warning(
            "Connect UI failed (%s) — attempt %d/%d, pausing connects %ds",
            type(error).__name__, failures, CONNECT_UI_FAILURE_LIMIT,
            CONNECT_UI_FAILURE_PAUSE_SECONDS,
        )
        enqueue_connect(
            campaign_id,
            delay_seconds=max(
                connect_delay_seconds(remaining),
                CONNECT_UI_FAILURE_PAUSE_SECONDS,
            ),
        )
        return

    logger.error(
        "Connect UI failed %d times in a row (%s) — connects disabled until "
        "the next window. Snapshot: %s. Fix the selector before restarting.",
        failures, type(error).__name__, DIAGNOSTICS_DIR,
    )
    if getattr(session, "page", None) is not None:
        capture_failure(session, error)
    profile.mark_exhausted(ActionLog.ActionType.CONNECT, reason="Connect UI")
    enqueue_connect(
        campaign_id, delay_seconds=seconds_until_next_connect_window(),
    )


def handle_connect(task, session, qualifiers):
    from linkedin.actions.connect import send_connection_request
    from linkedin.actions.status import get_connection_status
    from linkedin.tasks.scheduler import (
        connect_delay_seconds,
        enqueue_connect,
        seconds_until_connect_window,
        seconds_until_next_connect_window,
    )

    cfg = CAMPAIGN_CONFIG
    campaign = session.campaign
    campaign_id = campaign.pk

    # Sequence campaigns (Catch Up, follower nudges) are messaged directly and
    # have no qualification model. A leftover connect task is stale; finish it.
    if qualifiers.get(campaign.pk) is None:
        logger.warning(
            "[%s] connect skipped: campaign has no qualifier", campaign,
        )
        return

    strategy = strategy_for(campaign, qualifiers)

    def _reschedule():
        remaining = session.linkedin_profile.remaining_quota(
            ActionLog.ActionType.CONNECT,
        )
        enqueue_connect(campaign_id, delay_seconds=connect_delay_seconds(remaining))

    # --- Rate limit / daily window check ---
    remaining = session.linkedin_profile.remaining_quota(
        ActionLog.ActionType.CONNECT,
    )
    if not session.linkedin_profile.can_execute(ActionLog.ActionType.CONNECT):
        # Nothing changes before the day resets, so don't churn the queue.
        enqueue_connect(
            campaign_id, delay_seconds=seconds_until_next_connect_window(),
        )
        return

    # The window is daily: never start a connect just because a task was
    # seeded late (e.g. by reconcile after the window closed).
    wait = seconds_until_connect_window()
    if wait > 0:
        enqueue_connect(campaign_id, delay_seconds=wait)
        return

    # --- Get candidate ---
    try:
        candidate = strategy.find_candidate(session)
    except PlaywrightError as e:
        if is_page_crash_error(e):
            session.mark_page_crashed()
            raise
        _note_ui_failure(session, campaign_id, remaining, e)
        return
    if candidate is None:
        enqueue_connect(campaign_id, delay_seconds=cfg["connect_no_candidate_delay_seconds"])
        return

    public_id = candidate["public_identifier"]

    from linkedin.optout import is_finance_opted_out
    from linkedin.unfollow import is_unfollowed_no_contact

    if is_finance_opted_out(public_id):
        logger.info("connect skipped for %s: finance opt-out", public_id)
        _reschedule()
        return

    if is_unfollowed_no_contact(public_id):
        logger.info("connect skipped for %s: unfollowed / no-contact", public_id)
        _reschedule()
        return

    profile = candidate.get("profile") or candidate

    from crm.models import Deal

    deal = Deal.objects.filter(
        lead__public_identifier=public_id,
        campaign=session.campaign,
    ).first()
    reason = deal.reason if deal else ""
    stats = strategy.qualifier.explain(candidate, session) if strategy.qualifier else ""
    logger.info("[%s] %s", campaign, colored("\u25b6 connect", "cyan", attrs=["bold"]))
    logger.info("[%s] %s (%s) — %s", campaign, public_id, stats, reason or "")

    try:
        status = get_connection_status(session, profile)

        if status in (ProfileState.CONNECTED, ProfileState.PENDING):
            # set_profile_state triggers the scheduler hook, which enqueues
            # follow_up (CONNECTED) or check_pending (PENDING).
            session.linkedin_profile.reset_connect_ui_failures()
            clear_connect_park(session, public_id)
            set_profile_state(session, public_id, status.value)
            _reschedule()
            return

        # get_connection_status already navigated to the profile page
        new_state = send_connection_request(session=session, profile=profile)

        if new_state == ProfileState.QUALIFIED:
            # No Connect button found — track attempt, disqualify after MAX_CONNECT_ATTEMPTS
            session.linkedin_profile.reset_connect_ui_failures()
            attempts = increment_connect_attempts(session, public_id)
            if attempts >= MAX_CONNECT_ATTEMPTS:
                reason = f"Unreachable: no Connect button after {attempts} attempts"
                disqualify_lead(public_id)
                set_profile_state(session, public_id, ProfileState.FAILED.value, reason=reason)
                logger.warning("Disqualified %s — %s", public_id, reason)
            else:
                set_profile_state(session, public_id, new_state.value)
                logger.debug("%s: connect attempt %d/%d — no button found", public_id, attempts, MAX_CONNECT_ATTEMPTS)
        else:
            session.linkedin_profile.reset_connect_ui_failures()
            clear_connect_park(session, public_id)
            set_profile_state(session, public_id, new_state.value)
            session.linkedin_profile.record_action(
                ActionLog.ActionType.CONNECT, session.campaign,
            )

    except ReachedConnectionLimit as e:
        logger.warning("Rate limited: %s", e)
        session.linkedin_profile.reset_connect_ui_failures()
        session.linkedin_profile.mark_exhausted(ActionLog.ActionType.CONNECT)
        enqueue_connect(campaign_id, delay_seconds=seconds_until_connect_window())
        return
    except ProfileInaccessibleError as e:
        logger.warning("Profile inaccessible — marking FAILED: %s", e)
        session.linkedin_profile.reset_connect_ui_failures()
        set_profile_state(session, public_id, ProfileState.FAILED.value,
                          reason=f"Profile inaccessible: {e}")
    except SkipProfile as e:
        logger.warning("Skipping %s: %s", public_id, e)
        session.linkedin_profile.reset_connect_ui_failures()
        set_profile_state(session, public_id, ProfileState.FAILED.value)
    except PlaywrightError as e:
        if is_page_crash_error(e):
            session.mark_page_crashed()
            raise
        # A stale selector or an unexpected modal must not become a visit
        # loop. Park this lead; _note_ui_failure pauses or trips the breaker.
        park_connect_attempt(session, public_id, CONNECT_UI_FAILURE_COOLDOWN_MINUTES)
        _note_ui_failure(session, campaign_id, remaining, e)
        return

    _reschedule()
