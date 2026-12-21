"""First-message pump for sequence campaigns.

One ``send_intro`` task per sequence campaign acts as a pump: each run picks
the oldest READY_TO_MESSAGE deal, sends message 0 from the campaign's
sequence file, moves the deal to CONNECTED (which enqueues its follow-up),
then schedules the next pump inside the dedicated message hour.
"""
from __future__ import annotations

import logging

from django.utils import timezone
from termcolor import colored

from linkedin.db.deals import deal_to_send_profile, set_profile_state
from linkedin.enums import ProfileState
from linkedin.exceptions import LoginFailedError
from linkedin.models import ActionLog

logger = logging.getLogger(__name__)

MAX_INTRO_ATTEMPTS = 3


def handle_send_intro(task, session, qualifiers):
    from crm.models import Deal
    from linkedin.actions.message import send_raw_message
    from linkedin.tasks.scheduler import (
        enqueue_send_intro,
        message_delay_seconds,
        seconds_until_message_window,
    )
    from linkedin.tasks.sequence import get_sequence_messages, render_message

    campaign = session.campaign
    deal = (
        Deal.objects.filter(campaign=campaign, state=ProfileState.READY_TO_MESSAGE)
        .select_related("lead")
        .order_by("creation_date", "pk")
        .first()
    )
    if deal is None:
        return

    public_id = deal.lead.public_identifier
    logger.info(
        "[%s] %s %s",
        campaign, colored("\u25b6 send_intro", "green", attrs=["bold"]), public_id,
    )

    from linkedin.optout import enforce_finance_optout
    from linkedin.unfollow import enforce_unfollowed

    if enforce_finance_optout(deal.lead):
        logger.info("[%s] send_intro %s: finance opt-out — skipping", campaign, public_id)
        _schedule_next(campaign, session)
        return

    if enforce_unfollowed(deal.lead):
        logger.info("[%s] send_intro %s: unfollowed / no-contact — skipping", campaign, public_id)
        _schedule_next(campaign, session)
        return

    remaining = session.linkedin_profile.remaining_quota(
        ActionLog.ActionType.FOLLOW_UP, campaign=campaign,
    )
    if not session.linkedin_profile.can_execute(
        ActionLog.ActionType.FOLLOW_UP, campaign=campaign,
    ):
        enqueue_send_intro(campaign.pk, delay_seconds=message_delay_seconds(remaining))
        return

    # First messages run in the dedicated message hour.
    wait = seconds_until_message_window()
    if wait > 0:
        enqueue_send_intro(campaign.pk, delay_seconds=wait)
        return

    messages = get_sequence_messages(campaign)
    if not messages:
        logger.error(
            "[%s] send_intro: no messages in %r — campaign is stalled",
            campaign, campaign.sequence_file,
        )
        return

    summary = dict(deal.profile_summary or {})
    name = _resolve_name(deal, session, summary)
    message = render_message(
        messages[0], name=name, link=campaign.booking_link or "",
    )
    if not message:
        logger.warning(
            "[%s] send_intro %s: [Link] unresolved — set Campaign.booking_link",
            campaign, public_id,
        )
        enqueue_send_intro(campaign.pk, delay_seconds=24 * 3600)
        return

    profile = deal_to_send_profile(deal)
    if not profile["urn"]:
        logger.warning("[%s] send_intro %s: URN unresolved — retrying", campaign, public_id)
        _record_failure(deal, summary)
        _schedule_next(campaign, session)
        return

    if not send_raw_message(session, profile, message):
        logger.warning("[%s] send_intro %s: send failed", campaign, public_id)
        _record_failure(deal, summary)
        _schedule_next(campaign, session)
        return

    session.linkedin_profile.record_action(ActionLog.ActionType.FOLLOW_UP, campaign)
    if name:
        summary["seq_name"] = name
    summary["seq_started_at"] = timezone.now().isoformat()
    summary["seq_msg_index"] = 0
    deal.profile_summary = summary
    deal.save(update_fields=["profile_summary"])

    set_profile_state(session, public_id, ProfileState.CONNECTED.value)
    _schedule_next(campaign, session)


def _resolve_name(deal, session, summary) -> str:
    """First name for ``[Name]``; scrapes the profile when it is unknown."""
    stored = (summary.get("seq_name") or "").strip()
    if stored:
        return stored.split(" ")[0]
    if deal.lead.urn:
        return ""
    try:
        profile = deal.lead.get_profile(session)
    except LoginFailedError:
        raise
    except Exception:
        logger.exception("send_intro %s: profile fetch failed", deal.lead.public_identifier)
        return ""
    if not profile:
        return ""
    return (profile.get("first_name") or "").strip()


def _record_failure(deal, summary) -> None:
    attempts = int(summary.get("seq_attempts", 0)) + 1
    summary["seq_attempts"] = attempts
    deal.profile_summary = summary
    if attempts >= MAX_INTRO_ATTEMPTS:
        deal.state = ProfileState.FAILED
        deal.reason = "Intro message could not be sent (profile may not be messageable)"
        deal.save(update_fields=["profile_summary", "state", "reason"])
        logger.warning(
            "send_intro %s: giving up after %d attempts",
            deal.lead.public_identifier, attempts,
        )
    else:
        deal.save(update_fields=["profile_summary"])


def _schedule_next(campaign, session) -> None:
    from linkedin.tasks.scheduler import enqueue_send_intro, message_delay_seconds

    remaining = session.linkedin_profile.remaining_quota(
        ActionLog.ActionType.FOLLOW_UP, campaign=campaign,
    )
    enqueue_send_intro(campaign.pk, delay_seconds=message_delay_seconds(remaining))