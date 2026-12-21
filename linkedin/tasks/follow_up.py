# linkedin/tasks/follow_up.py
"""Follow-up task — agentic for discovery campaigns, deterministic for sequences.

Sequence campaigns (Catch Up, follower nudges) delegate to
``tasks/sequence.py``. Every other campaign runs the LLM agent.
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.utils import timezone
from termcolor import colored

from linkedin.db.deals import deal_to_send_profile
from linkedin.models import ActionLog
from linkedin.tasks.sequence import handle_sequence_follow_up, is_handed_off, is_sequence_campaign

logger = logging.getLogger(__name__)

# Required silence between nudges scales with unanswered count:
# 1 unanswered → 3d, 2 → 6d, 3 → 9d. Skips the LLM call while open.
MIN_DAYS_PER_UNANSWERED = 3


def _too_soon_to_nudge(deal) -> bool:
    """Wait `unanswered_count * MIN_DAYS_PER_UNANSWERED` days between nudges."""
    from chat.models import ChatMessage
    from django.contrib.contenttypes.models import ContentType

    ct = ContentType.objects.get_for_model(type(deal.lead))
    messages = ChatMessage.objects.filter(content_type=ct, object_id=deal.lead_id)

    last = messages.order_by("-creation_date").first()
    if last is None or not last.is_outgoing:
        return False

    last_reply = messages.filter(is_outgoing=False).order_by("-creation_date").first()
    nudges = messages.filter(is_outgoing=True)
    if last_reply:
        nudges = nudges.filter(creation_date__gt=last_reply.creation_date)

    required = timedelta(days=nudges.count() * MIN_DAYS_PER_UNANSWERED)
    return timezone.now() - last.creation_date < required


def handle_follow_up(task, session, qualifiers):
    from crm.models import Deal
    from linkedin.actions.message import send_raw_message
    from linkedin.agents.follow_up import run_follow_up_agent
    from linkedin.conf import CAMPAIGN_CONFIG
    from linkedin.db.deals import set_profile_state
    from linkedin.db.summaries import materialize_profile_summary_if_missing
    from linkedin.enums import ProfileState
    from linkedin.tasks.scheduler import connect_phase_active, enqueue_follow_up

    payload = task.payload
    public_id = payload["public_id"]
    campaign_id = payload["campaign_id"]

    logger.info(
        "[%s] %s %s",
        session.campaign, colored("\u25b6 follow_up", "green", attrs=["bold"]), public_id,
    )

    # Daily order: catchups → connects → follow-ups. While the connect batch
    # still needs the queue, park the follow-up and re-check shortly. The
    # connect window closing (or the quota being spent) releases it.
    if connect_phase_active(session):
        logger.info(
            "[%s] follow_up %s: connect phase active — deferring",
            session.campaign, public_id,
        )
        enqueue_follow_up(
            campaign_id, public_id,
            delay_seconds=CAMPAIGN_CONFIG["follow_up_connect_phase_recheck_seconds"],
        )
        return

    # Rate limit check
    if not session.linkedin_profile.can_execute(
        ActionLog.ActionType.FOLLOW_UP, campaign=session.campaign,
    ):
        enqueue_follow_up(campaign_id, public_id, delay_seconds=3600)
        return

    deal = (
        Deal.objects.filter(lead__public_identifier=public_id, campaign=session.campaign)
        .select_related("lead", "campaign")
        .first()
    )
    if deal is None:
        logger.warning("follow_up: no Deal for %s — skipping", public_id)
        return

    from linkedin.optout import enforce_finance_optout
    from linkedin.unfollow import enforce_unfollowed

    if enforce_finance_optout(deal.lead):
        logger.info(
            "[%s] follow_up %s: finance opt-out — closing", session.campaign, public_id,
        )
        return

    if enforce_unfollowed(deal.lead):
        logger.info(
            "[%s] follow_up %s: unfollowed / no-contact — closing", session.campaign, public_id,
        )
        return

    if is_sequence_campaign(deal.campaign) and not is_handed_off(deal):
        handle_sequence_follow_up(task, session, deal)
        return

    if _too_soon_to_nudge(deal):
        logger.info("[%s] follow_up %s: too soon to nudge — re-enqueuing", session.campaign, public_id)
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
        return

    materialize_profile_summary_if_missing(deal, session)
    decision = run_follow_up_agent(session, deal)

    if decision.finance_opt_out:
        from linkedin.optout import mark_finance_optout

        mark_finance_optout(
            deal.lead,
            reason="Agent-detected finance opt-out",
            source="follow_up_agent",
        )
        logger.info(
            "[%s] follow_up %s: finance opt-out — closed", session.campaign, public_id,
        )
        return

    profile = deal_to_send_profile(deal)

    if decision.action == "send_message":
        logger.info("[%s] follow_up message for %s: %s", session.campaign, public_id, decision.message)
        sent = send_raw_message(session, profile, decision.message)
        if not sent:
            set_profile_state(session, public_id, ProfileState.QUALIFIED.value)
            logger.warning("follow_up for %s: send failed — moving to QUALIFIED for re-connection", public_id)
            return
        session.linkedin_profile.record_action(
            ActionLog.ActionType.FOLLOW_UP, session.campaign,
        )
        enqueue_follow_up(campaign_id, public_id, delay_seconds=decision.follow_up_hours * 3600)

    elif decision.action == "mark_completed":
        set_profile_state(session, public_id, ProfileState.COMPLETED.value, outcome=decision.outcome)
        logger.info("[%s] follow_up completed for %s: outcome=%s", session.campaign, public_id, decision.outcome)

    elif decision.action == "wait":
        enqueue_follow_up(campaign_id, public_id, delay_seconds=decision.follow_up_hours * 3600)