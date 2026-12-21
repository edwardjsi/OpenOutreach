# linkedin/tasks/catchup.py
"""Catch Up automation: scan the LinkedIn page and send captured drafts."""
from __future__ import annotations

import logging
import random
from datetime import timedelta

from django.utils import timezone

from linkedin.conf import (
    CATCHUP_EVENT_DEDUPE_DAYS,
    CATCHUP_ENABLED,
    CATCHUP_MAX_ATTEMPTS,
)
from linkedin.enums import ProfileState
from linkedin.exceptions import LoginFailedError
from linkedin.models import ActionLog, DraftedCatchUp
from linkedin.url_utils import url_to_public_id

logger = logging.getLogger(__name__)

CATCHUP_CAMPAIGN_NAME = "Catch Up"
CATCHUP_SEQUENCE_FILE = "catchup_messages.md"

# Appended to a one-off acknowledgment when the lead is already mid-sequence.
CATCHUP_ACK_REMINDER = (
    "Quick context too: I do retirement planning with IT professionals, and I "
    "keep a 15-question self-assessment that shows where the gaps usually are. "
    "It's worth a serious look when you get a few minutes — want me to send it over?"
)

# Opted-out leads get the event wish only; no survey nudge, no sequence.
CATCHUP_OPTOUT_REFERRAL = (
    "Small note: if someone you know is looking for a plain-English second "
    "opinion on their retirement planning, feel free to pass my name along "
    "— no pressure at all."
)


def get_catchup_campaign(session):
    """Return this user's Catch Up campaign, creating it if needed."""
    from linkedin.models import Campaign

    campaign, _ = Campaign.objects.get_or_create(
        name=CATCHUP_CAMPAIGN_NAME,
        defaults={
            "campaign_objective": "Automated LinkedIn Catch Up messages.",
            "kind": Campaign.Kind.SEQUENCE,
            "sequence_file": CATCHUP_SEQUENCE_FILE,
        },
    )
    updates = []
    if campaign.kind != Campaign.Kind.SEQUENCE:
        campaign.kind = Campaign.Kind.SEQUENCE
        updates.append("kind")
    if not campaign.sequence_file:
        campaign.sequence_file = CATCHUP_SEQUENCE_FILE
        updates.append("sequence_file")
    if updates:
        campaign.save(update_fields=updates)
    campaign.users.add(session.django_user)
    return campaign


def _active_catchup_deal(public_id: str):
    """Return the lead's active (CONNECTED) Catch Up Deal, if any."""
    from crm.models import Deal

    return (
        Deal.objects.filter(
            lead__public_identifier=public_id,
            campaign__name=CATCHUP_CAMPAIGN_NAME,
            state=ProfileState.CONNECTED.value,
        )
        .first()
    )


def _pending_or_recent_draft(profile_url: str, event_type: str):
    """Return the draft that should absorb this card, or None for a new one.

    A PENDING draft is reused so retries carry on. A draft created within
    ``CATCHUP_EVENT_DEDUPE_DAYS`` suppresses the still-visible card; an older
    one is treated as a new occurrence (a birthday next year).
    """
    pending = (
        DraftedCatchUp.objects.filter(
            profile_url=profile_url,
            event_type=event_type,
            status=DraftedCatchUp.Status.PENDING,
        )
        .order_by("-created_at")
        .first()
    )
    if pending is not None:
        return pending
    cutoff = timezone.now() - timedelta(days=CATCHUP_EVENT_DEDUPE_DAYS)
    return (
        DraftedCatchUp.objects.filter(
            profile_url=profile_url,
            event_type=event_type,
            created_at__gte=cutoff,
        )
        .order_by("-created_at")
        .first()
    )


def _opted_out_greeting(draft) -> str:
    """Card wish plus a light referral line; no survey reminder."""
    wish = draft.draft_text.strip()
    if not wish:
        return CATCHUP_OPTOUT_REFERRAL
    return f"{wish}\n\n{CATCHUP_OPTOUT_REFERRAL}"


def _jitter(seconds: float) -> float:
    return seconds * random.uniform(0.9, 1.0)


def _acknowledgment_message(draft) -> str:
    """Card wish plus a reminder to look at the self-assessment."""
    wish = draft.draft_text.strip()
    if not wish:
        return CATCHUP_ACK_REMINDER
    return f"{wish}\n\n{CATCHUP_ACK_REMINDER}"


def handle_catchup_scan(task, session, qualifiers):
    """Daily scan: capture Catch Up cards and queue one send per draft."""
    from linkedin.actions.catchup import scan_catchup_cards
    from linkedin.tasks.scheduler import (
        align_pending_connects,
        catchup_send_interval_seconds,
        catchup_scan_delay_seconds,
        enqueue_catchup_scan,
        enqueue_send_catchup,
        reanchor_connect_window,
    )

    if not CATCHUP_ENABLED:
        enqueue_catchup_scan(delay_seconds=catchup_scan_delay_seconds())
        return

    try:
        cards = scan_catchup_cards(session)
    except LoginFailedError:
        raise
    except Exception:
        logger.exception("Catch Up scan failed")
        enqueue_catchup_scan(delay_seconds=catchup_scan_delay_seconds())
        return

    eligible = []
    for card in cards:
        public_id = url_to_public_id(card["profile_url"])
        if not public_id:
            continue

        draft = _pending_or_recent_draft(
            card["profile_url"], card["event_type"],
        )
        if draft is None:
            draft = DraftedCatchUp.objects.create(
                profile_url=card["profile_url"],
                name=card["name"],
                event_type=card["event_type"],
                draft_text=card["draft_text"],
            )
        elif draft.status != DraftedCatchUp.Status.PENDING:
            continue
        if draft.attempts >= CATCHUP_MAX_ATTEMPTS:
            draft.status = DraftedCatchUp.Status.FAILED
            draft.save(update_fields=["status"])
            continue

        eligible.append(draft)

    # Catch Up owns the first slot of the day. The batch is compressed so it
    # finishes fast, then the connect window is re-anchored to the end of the
    # batch so the full daily connect quota still fits.
    spacing = catchup_send_interval_seconds(len(eligible))
    for index, draft in enumerate(eligible):
        enqueue_send_catchup(draft.pk, delay_seconds=_jitter(index * spacing))
    queued = len(eligible)

    batch_seconds = (queued - 1) * spacing if queued else 0
    anchor_at = timezone.now() + timedelta(seconds=batch_seconds + 60)
    reanchor_connect_window(session.linkedin_profile, when=anchor_at)
    align_pending_connects(now=anchor_at)

    logger.info(
        "Catch Up backlog: %d card(s): %s",
        queued, ", ".join(d.name for d in eligible) or "(none)",
    )
    logger.info(
        "Catch Up scan: %d card(s), %d send(s) queued — batch done in ~%dm, then connects",
        len(cards), queued, int(batch_seconds // 60),
    )
    enqueue_catchup_scan(delay_seconds=catchup_scan_delay_seconds())


def handle_send_catchup(task, session, qualifiers):
    """Send one captured Catch Up draft, then seed its follow-up sequence.

    When the lead already has an active Catch Up sequence (a CONNECTED Deal in
    the Catch Up campaign), the card's suggestion is sent as a one-off
    acknowledgment and the running sequence is left untouched: its event type,
    start anchor and step index stay exactly where they were. A lead with no
    active sequence gets a fresh sequence for this event.
    """
    from crm.models import Deal, Lead
    from linkedin.actions.catchup import send_catchup_message
    from linkedin.optout import is_finance_opted_out
    from linkedin.unfollow import is_unfollowed_no_contact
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

    opted_out = is_finance_opted_out(public_id)
    unfollowed = is_unfollowed_no_contact(public_id)
    greeting_only = opted_out or unfollowed

    campaign = get_catchup_campaign(session)
    session.campaign = campaign

    if not session.linkedin_profile.can_execute(
        ActionLog.ActionType.FOLLOW_UP, campaign=campaign,
    ):
        enqueue_send_catchup(draft.pk, delay_seconds=3600)
        return

    active_deal = _active_catchup_deal(public_id)
    if greeting_only:
        message = _opted_out_greeting(draft)
    elif active_deal is not None:
        message = _acknowledgment_message(draft)
    else:
        message = draft.draft_text

    try:
        send_catchup_message(session, draft.name, message)
    except LoginFailedError:
        raise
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

    if greeting_only:
        session.linkedin_profile.record_action(ActionLog.ActionType.FOLLOW_UP, campaign)
        reason = "opted out" if opted_out else "unfollowed / no-contact"
        logger.info(
            "Catch Up: wished %s (%s) — %s, greeting only",
            draft.name, draft.event_type, reason,
        )
        return

    if active_deal is not None:
        session.linkedin_profile.record_action(ActionLog.ActionType.FOLLOW_UP, campaign)
        logger.info(
            "Catch Up: acknowledged %s (%s) — active sequence left untouched",
            draft.name, draft.event_type,
        )
        return

    lead, _ = Lead.objects.get_or_create(
        public_identifier=public_id,
        defaults={"linkedin_url": draft.profile_url},
    )
    if lead.linkedin_url != draft.profile_url:
        lead.linkedin_url = draft.profile_url
        lead.save(update_fields=["linkedin_url"])

    summary = {
        "seq_event_type": draft.event_type,
        "seq_name": draft.name,
        "seq_started_at": now.isoformat(),
        "seq_msg_index": 0,
    }
    deal, created = Deal.objects.get_or_create(
        lead=lead,
        campaign=campaign,
        defaults={"state": ProfileState.CONNECTED.value, "profile_summary": summary},
    )
    if not created:
        # The previous sequence is over (completed, failed, ...). Start a
        # fresh sequence for this event instead of reusing stale keys.
        merged = dict(deal.profile_summary or {})
        merged.update(summary)
        merged.pop("seq_handoff_at", None)
        deal.profile_summary = merged
        deal.state = ProfileState.CONNECTED.value
        deal.outcome = ""
        deal.reason = ""
        deal.save(update_fields=["profile_summary", "state", "outcome", "reason"])

    session.linkedin_profile.record_action(ActionLog.ActionType.FOLLOW_UP, campaign)
    on_deal_state_entered(deal)
    logger.info(
        "Catch Up sent to %s (%s) — follow-up scheduled",
        draft.name, draft.event_type,
    )