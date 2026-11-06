# linkedin/tasks/catchup.py
"""Catch Up automation: scan the LinkedIn page and send captured drafts."""
from __future__ import annotations

import logging
import random

from django.utils import timezone

from linkedin.conf import (
    CATCHUP_ENABLED,
    CATCHUP_MAX_ATTEMPTS,
    CATCHUP_SEND_MAX_DELAY_SECONDS,
    CATCHUP_SEND_MIN_DELAY_SECONDS,
)
from linkedin.enums import ProfileState
from linkedin.models import ActionLog, DraftedCatchUp
from linkedin.url_utils import url_to_public_id

logger = logging.getLogger(__name__)

CATCHUP_CAMPAIGN_NAME = "Catch Up"


def is_catchup_campaign(campaign) -> bool:
    return bool(campaign) and campaign.name == CATCHUP_CAMPAIGN_NAME


def get_catchup_campaign(session):
    """Return this user's Catch Up campaign, creating it if needed."""
    from linkedin.models import Campaign

    campaign, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={
            "campaign_objective": "Automated LinkedIn Catch Up messages.",
        },
    )
    campaign.users.add(session.django_user)
    return campaign


def _already_engaged(public_id: str) -> bool:
    """True when the lead already has a non-failed Deal in any campaign."""
    from crm.models import Deal

    return (
        Deal.objects.filter(lead__public_identifier=public_id)
        .exclude(state=ProfileState.FAILED)
        .exists()
    )


def _should_skip(public_id: str) -> bool:
    from crm.models import Lead

    lead = Lead.objects.filter(public_identifier=public_id).first()
    if lead and lead.disqualified:
        return True
    return _already_engaged(public_id)


def _jitter(seconds: float) -> float:
    return seconds + random.uniform(0, 60)


def handle_catchup_scan(task, session, qualifiers):
    """Daily scan: capture Catch Up cards and queue one send per draft."""
    from linkedin.actions.catchup import scan_catchup_cards
    from linkedin.tasks.scheduler import (
        catchup_scan_delay_seconds,
        enqueue_catchup_scan,
        enqueue_send_catchup,
    )

    if not CATCHUP_ENABLED:
        enqueue_catchup_scan(delay_seconds=catchup_scan_delay_seconds())
        return

    try:
        cards = scan_catchup_cards(session)
    except Exception:
        logger.exception("Catch Up scan failed")
        enqueue_catchup_scan(delay_seconds=catchup_scan_delay_seconds())
        return

    queued = 0
    delay = CATCHUP_SEND_MIN_DELAY_SECONDS
    spacing = (CATCHUP_SEND_MIN_DELAY_SECONDS + CATCHUP_SEND_MAX_DELAY_SECONDS) / 2

    for card in cards:
        public_id = url_to_public_id(card["profile_url"])
        if not public_id or _should_skip(public_id):
            continue

        draft, created = DraftedCatchUp.objects.get_or_create(
            profile_url=card["profile_url"],
            defaults={
                "name": card["name"],
                "event_type": card["event_type"],
                "draft_text": card["draft_text"],
            },
        )
        if not created and draft.status != DraftedCatchUp.Status.PENDING:
            continue
        if not created and draft.attempts >= CATCHUP_MAX_ATTEMPTS:
            draft.status = DraftedCatchUp.Status.FAILED
            draft.save(update_fields=["status"])
            continue

        enqueue_send_catchup(draft.pk, delay_seconds=_jitter(delay))
        queued += 1
        delay += spacing

    logger.info(
        "Catch Up scan: %d card(s), %d send(s) queued", len(cards), queued,
    )
    enqueue_catchup_scan(delay_seconds=catchup_scan_delay_seconds())


def handle_send_catchup(task, session, qualifiers):
    """Send one captured Catch Up draft, then seed its follow-up sequence."""
    from crm.models import Deal, Lead
    from linkedin.actions.catchup import send_catchup_message
    from linkedin.tasks.scheduler import enqueue_send_catchup, on_deal_state_entered

    if not CATCHUP_ENABLED:
        return

    draft = DraftedCatchUp.objects.filter(
        pk=task.payload.get("draft_id"),
    ).first()
    if draft is None or draft.status != DraftedCatchUp.Status.PENDING:
        return

    public_id = url_to_public_id(draft.profile_url)
    if not public_id:
        draft.status = DraftedCatchUp.Status.FAILED
        draft.save(update_fields=["status"])
        return

    if _should_skip(public_id):
        draft.status = DraftedCatchUp.Status.SKIPPED
        draft.save(update_fields=["status"])
        logger.info("Catch Up: skipped %s (already engaged)", draft.name)
        return

    if not session.linkedin_profile.can_execute(ActionLog.ActionType.FOLLOW_UP):
        enqueue_send_catchup(draft.pk, delay_seconds=3600)
        return

    campaign = get_catchup_campaign(session)
    session.campaign = campaign

    try:
        send_catchup_message(session, draft.name, draft.draft_text)
    except Exception as exc:
        draft.attempts += 1
        if draft.attempts >= CATCHUP_MAX_ATTEMPTS:
            draft.status = DraftedCatchUp.Status.FAILED
        draft.save(update_fields=["attempts", "status"])
        logger.warning(
            "Catch Up send failed for %s (%d/%d): %s",
            draft.name, draft.attempts, CATCHUP_MAX_ATTEMPTS, exc,
        )
        if draft.status == DraftedCatchUp.Status.PENDING:
            enqueue_send_catchup(draft.pk, delay_seconds=3600)
        return

    now = timezone.now()
    draft.status = DraftedCatchUp.Status.SENT
    draft.sent_at = now
    draft.attempts += 1
    draft.save(update_fields=["status", "sent_at", "attempts"])

    lead, _ = Lead.objects.get_or_create(
        public_identifier=public_id,
        defaults={"linkedin_url": draft.profile_url},
    )
    if lead.linkedin_url != draft.profile_url:
        lead.linkedin_url = draft.profile_url
        lead.save(update_fields=["linkedin_url"])

    summary = {
        "event_type": draft.event_type,
        "name": draft.name,
        "catchup_sent_at": now.isoformat(),
        "catchup_msg_index": 0,
    }
    deal, created = Deal.objects.get_or_create(
        lead=lead,
        campaign=campaign,
        defaults={"state": ProfileState.CONNECTED.value, "profile_summary": summary},
    )
    if not created:
        if deal.state == ProfileState.COMPLETED:
            draft.status = DraftedCatchUp.Status.SKIPPED
            draft.save(update_fields=["status"])
            return
        merged = dict(deal.profile_summary or {})
        merged.update({
            "event_type": draft.event_type,
            "name": draft.name,
            "catchup_sent_at": merged.get("catchup_sent_at") or now.isoformat(),
        })
        merged.setdefault("catchup_msg_index", 0)
        deal.profile_summary = merged
        deal.state = ProfileState.CONNECTED.value
        deal.save(update_fields=["profile_summary", "state"])

    session.linkedin_profile.record_action(ActionLog.ActionType.FOLLOW_UP, campaign)
    on_deal_state_entered(deal)
    logger.info(
        "Catch Up sent to %s (%s) — follow-up scheduled",
        draft.name, draft.event_type,
    )
