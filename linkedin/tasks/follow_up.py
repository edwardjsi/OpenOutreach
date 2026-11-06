# linkedin/tasks/follow_up.py
"""Follow-up task — runs the agentic follow-up for one CONNECTED profile."""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from django.utils import timezone
from termcolor import colored

from linkedin.models import ActionLog
from linkedin.tasks.catchup import is_catchup_campaign

logger = logging.getLogger(__name__)

# Required silence between nudges scales with unanswered count:
# 1 unanswered → 3d, 2 → 6d, 3 → 9d. Skips the LLM call while open.
MIN_DAYS_PER_UNANSWERED = 3

# Day offsets for the Catch Up sequences in catchup_messages.md. Index 0 is
# the initial message (already sent); index 1 is the first nudge.
CATCHUP_INTERVALS = [0, 2, 6, 13, 20, 29, 44]


def get_catchup_messages(event_type: str = "") -> list[str]:
    """Return the message sequence for *event_type* from catchup_messages.md."""
    from linkedin.conf import ROOT_DIR

    filepath = ROOT_DIR / "catchup_messages.md"
    if not filepath.exists():
        return []

    content = filepath.read_text(encoding="utf-8")
    sections = re.split(r"^##\s+", content, flags=re.MULTILINE)

    target = None
    if event_type:
        for section in sections[1:]:
            heading = section.split("\n", 1)[0].strip().lower()
            if event_type.lower() in heading or heading in event_type.lower():
                target = section
                break
    if target is None and len(sections) > 1:
        target = sections[1]
    if target is None:
        target = content

    blocks = re.findall(r'^>\s*"(.*?)"', target, flags=re.MULTILINE)
    return [block.strip() for block in blocks if block.strip()]


def _load_deal_messages(deal) -> list:
    from chat.models import ChatMessage
    from django.contrib.contenttypes.models import ContentType

    ct = ContentType.objects.get_for_model(type(deal.lead))
    return list(
        ChatMessage.objects.filter(content_type=ct, object_id=deal.lead_id)
        .order_by("creation_date")
    )


def _handle_catchup_follow_up(task, session, deal) -> None:
    """Deterministic sequence for the Catch Up campaign."""
    from crm.models import Outcome
    from linkedin.actions.message import send_raw_message
    from linkedin.db.chat import sync_conversation
    from linkedin.db.deals import set_profile_state
    from linkedin.enums import ProfileState
    from linkedin.tasks.scheduler import enqueue_follow_up

    public_id = deal.lead.public_identifier
    campaign_id = deal.campaign_id

    if not session.linkedin_profile.can_execute(ActionLog.ActionType.FOLLOW_UP):
        enqueue_follow_up(campaign_id, public_id, delay_seconds=3600)
        return

    # send_raw_message navigates by URN; the Catch Up scan creates the Lead
    # from a profile URL without scraping, so resolve it on first touch.
    try:
        deal.lead.get_urn(session)
    except Exception:
        logger.exception("catch-up follow-up: could not resolve URN for %s", public_id)
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
        return

    try:
        sync_conversation(session, public_id)
    except Exception:
        logger.exception("catch-up follow-up: chat sync failed for %s", public_id)

    if any(not message.is_outgoing for message in _load_deal_messages(deal)):
        set_profile_state(
            session, public_id, ProfileState.COMPLETED.value,
            outcome=Outcome.UNKNOWN, reason="Replied to catch-up",
        )
        return

    summary = dict(deal.profile_summary or {})
    event_type = summary.get("event_type") or "Catch Up"
    sent_at_raw = summary.get("catchup_sent_at")

    if not sent_at_raw:
        # Deals created by the branch-era manual flow have no send marker.
        # Reconstruct it from chat history (or the Deal creation time) and
        # continue from however many nudges already went out.
        outgoing = [m for m in _load_deal_messages(deal) if m.is_outgoing]
        sent_at = outgoing[0].creation_date if outgoing else deal.creation_date
        summary.setdefault("catchup_msg_index", max(len(outgoing) - 1, 0))
        summary["catchup_sent_at"] = sent_at.isoformat()
        deal.profile_summary = summary
        deal.save(update_fields=["profile_summary"])
    else:
        sent_at = datetime.fromisoformat(sent_at_raw)
        if timezone.is_naive(sent_at):
            sent_at = timezone.make_aware(sent_at)

    messages = get_catchup_messages(event_type)
    index = int(summary.get("catchup_msg_index", 0))
    next_index = index + 1
    if next_index >= len(messages):
        set_profile_state(
            session, public_id, ProfileState.COMPLETED.value,
            outcome=Outcome.UNRESPONSIVE, reason="Catch-up sequence exhausted",
        )
        return

    due_at = sent_at + timedelta(days=CATCHUP_INTERVALS[next_index])
    remaining = (due_at - timezone.now()).total_seconds()
    if remaining > 0:
        enqueue_follow_up(campaign_id, public_id, delay_seconds=remaining)
        return

    first_name = (summary.get("name") or public_id).split(" ")[0]
    message = messages[next_index].replace("[Name]", first_name)
    if "[Link]" in message:
        link = (deal.campaign.booking_link or "").strip()
        if not link:
            logger.warning(
                "catch-up follow-up %s: [Link] unresolved — set Campaign.booking_link",
                public_id,
            )
            enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
            return
        message = message.replace("[Link]", link)

    if not send_raw_message(session, _build_send_profile(deal), message):
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
        return

    session.linkedin_profile.record_action(
        ActionLog.ActionType.FOLLOW_UP, deal.campaign,
    )
    summary["catchup_msg_index"] = next_index
    deal.profile_summary = summary
    deal.save(update_fields=["profile_summary"])

    if next_index + 1 < len(CATCHUP_INTERVALS):
        delta_days = CATCHUP_INTERVALS[next_index + 1] - CATCHUP_INTERVALS[next_index]
        enqueue_follow_up(campaign_id, public_id, delay_seconds=delta_days * 24 * 3600)
    else:
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)


def _build_send_profile(deal) -> dict:
    """Minimal profile dict for ``send_raw_message`` and its fallbacks.

    Populated from the Lead row — all three send strategies (popup,
    direct-thread, API) now navigate by URN so no human-readable name
    is required.
    """
    lead = deal.lead
    return {
        "public_identifier": lead.public_identifier,
        "urn": lead.urn or "",
    }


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
    from linkedin.db.deals import set_profile_state
    from linkedin.db.summaries import materialize_profile_summary_if_missing
    from linkedin.enums import ProfileState
    from linkedin.tasks.scheduler import enqueue_follow_up

    payload = task.payload
    public_id = payload["public_id"]
    campaign_id = payload["campaign_id"]

    logger.info(
        "[%s] %s %s",
        session.campaign, colored("\u25b6 follow_up", "green", attrs=["bold"]), public_id,
    )

    # Rate limit check
    if not session.linkedin_profile.can_execute(ActionLog.ActionType.FOLLOW_UP):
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

    if is_catchup_campaign(deal.campaign):
        _handle_catchup_follow_up(task, session, deal)
        return

    if _too_soon_to_nudge(deal):
        logger.info("[%s] follow_up %s: too soon to nudge — re-enqueuing", session.campaign, public_id)
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
        return

    materialize_profile_summary_if_missing(deal, session)
    decision = run_follow_up_agent(session, deal)

    profile = _build_send_profile(deal)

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
