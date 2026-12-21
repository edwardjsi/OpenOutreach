"""Deterministic message sequences for ``Campaign.Kind.SEQUENCE`` campaigns.

Sequence campaigns message an imported list directly — no search, no
qualification, no connection request. The first message is sent by the
``send_intro`` pump (``tasks/intro.py``); later touches are driven by the
``follow_up`` task on the day offsets in ``SEQUENCE_INTERVALS``. The offsets
are anchored to the intro send (``seq_started_at``), so each step keeps its own
calendar day even when an earlier send ran late.

The copy lives in a per-campaign markdown file (``Campaign.sequence_file``).
Quoted blocks are messages, in order:

    ## Section
    > "Message one"
    > "Message two"

``[Name]`` becomes the lead's first name (``"there"`` when unknown) and
``[Link]`` becomes ``Campaign.booking_link``. Any incoming reply ends the
sequence.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta

from django.utils import timezone

from linkedin.exceptions import LoginFailedError, SequenceTemplateError
from linkedin.models import ActionLog, Campaign

logger = logging.getLogger(__name__)

# Day offsets for every sequence. Index 0 is the intro (already sent by the
# send_intro pump); index 1 is the first nudge.
SEQUENCE_INTERVALS = [0, 2, 6, 13, 20, 29, 44]

# Tightest gap in the sequence: a backlogged step never fires closer than this,
# so a sequence that fell behind catches up without bursting.
MIN_STEP_GAP_SECONDS = min(
    later - earlier
    for earlier, later in zip(SEQUENCE_INTERVALS, SEQUENCE_INTERVALS[1:])
) * 24 * 3600

_QUOTED = re.compile(r'^>\s*"(.*?)"', re.MULTILINE)

_GENERIC_HEADINGS = {"catch up", "general", "default"}
_LEFTOVER_PLACEHOLDER = re.compile(r"\[[^\]]*\]")


def is_sequence_campaign(campaign) -> bool:
    return bool(campaign) and campaign.kind == Campaign.Kind.SEQUENCE


def get_sequence_messages(campaign, event_type: str = "") -> list[str]:
    """Return the quoted messages for *campaign* from its sequence file.

    When *event_type* is given (Catch Up), the matching ``##`` section is
    used. Without it, the first section is used — or the whole file when
    there are no headings.
    """
    from linkedin.conf import ROOT_DIR

    filename = (campaign.sequence_file or "").strip()
    if not filename:
        return []
    filepath = ROOT_DIR / filename
    if not filepath.exists():
        logger.error("Sequence file not found: %s", filepath)
        return []

    content = filepath.read_text(encoding="utf-8")
    sections = re.split(r"^##\s+", content, flags=re.MULTILINE)
    target = sections[1] if len(sections) > 1 else content

    if event_type:
        generic = None
        for section in sections[1:]:
            heading = section.split("\n", 1)[0].strip().lower()
            if heading in _GENERIC_HEADINGS:
                generic = section
                continue
            if event_type.lower() in heading or heading in event_type.lower():
                target = section
                break
        else:
            if generic is None:
                logger.warning(
                    "No sequence section for event type %r in %s",
                    event_type, filename,
                )
                return []
            logger.warning(
                "No sequence section for event type %r in %s — using the generic section",
                event_type, filename,
            )
            target = generic

    return [block.strip() for block in _QUOTED.findall(target) if block.strip()]


def render_message(message: str, *, name: str = "", link: str = "") -> str:
    """Substitute ``[Name]`` / ``[Link]``; return "" when a link is missing.

    Sending copy that still contains ``[insert ...]`` to a real lead is worse
    than failing the task, so an unresolved placeholder raises.
    """
    rendered = message.replace("[Name]", name.strip() or "there")
    if "[Link]" in rendered:
        if not link.strip():
            return ""
        rendered = rendered.replace("[Link]", link.strip())
    leftover = _LEFTOVER_PLACEHOLDER.search(rendered)
    if leftover:
        raise SequenceTemplateError(
            f"unresolved placeholder {leftover.group(0)!r} in sequence message: {message!r}"
        )
    return rendered


def _display_name(deal) -> str:
    summary = deal.profile_summary or {}
    raw = (summary.get("seq_name") or "").strip()
    if raw:
        return raw.split(" ")[0]
    return ""


def _load_messages(deal) -> list:
    from chat.models import ChatMessage
    from django.contrib.contenttypes.models import ContentType

    ct = ContentType.objects.get_for_model(type(deal.lead))
    return list(
        ChatMessage.objects.filter(content_type=ct, object_id=deal.lead_id)
        .order_by("creation_date")
    )


HANDOFF_KEY = "seq_handoff_at"


def is_handed_off(deal) -> bool:
    """True once a lead reply has moved the thread to the LLM agent."""
    return bool((deal.profile_summary or {}).get(HANDOFF_KEY))


def hand_off_to_agent(deal, *, delay_seconds: float = 0) -> None:
    """Freeze the deterministic sequence and queue one agent turn.

    The agent answers the lead's message and makes the ask. `seq_handoff_at`
    stops future sequence steps from firing and routes ``handle_follow_up``
    away from this module.
    """
    from linkedin.tasks.scheduler import enqueue_follow_up

    summary = dict(deal.profile_summary or {})
    summary[HANDOFF_KEY] = timezone.now().isoformat()
    deal.profile_summary = summary
    deal.save(update_fields=["profile_summary"])
    public_id = deal.lead.public_identifier
    enqueue_follow_up(deal.campaign_id, public_id, delay_seconds=delay_seconds)
    logger.info("%s replied to a sequence — handed off to the follow-up agent", public_id)


def _delay_to_next_step(started: datetime, index: int) -> float:
    """Seconds until step ``index + 1`` is due, never shorter than one step gap.

    The day offsets are anchored to ``started`` (the intro send), not to the
    previous step, so a late nudge pulls the rest of the sequence back onto its
    calendar days instead of pushing every later step out by the same lag. The
    floor only applies once the sequence has fallen so far behind that the next
    due instant is already past — a burst of queued nudges would look robotic.
    """
    if index + 1 >= len(SEQUENCE_INTERVALS):
        return 24 * 3600  # one more wake to close an exhausted sequence
    next_due = started + timedelta(days=SEQUENCE_INTERVALS[index + 1])
    return max(
        (next_due - timezone.now()).total_seconds(),
        MIN_STEP_GAP_SECONDS,
    )


def handle_sequence_follow_up(task, session, deal) -> None:
    """Advance one deterministic sequence step for *deal*."""
    from crm.models import Outcome
    from linkedin.actions.message import send_raw_message
    from linkedin.db.chat import sync_conversation
    from linkedin.db.deals import deal_to_send_profile, set_profile_state
    from linkedin.enums import ProfileState
    from linkedin.tasks.scheduler import (
        enqueue_follow_up,
        message_window_closed_for_today,
        seconds_until_message_window,
    )

    public_id = deal.lead.public_identifier
    campaign_id = deal.campaign_id
    campaign = deal.campaign

    from linkedin.optout import enforce_finance_optout

    if enforce_finance_optout(deal.lead):
        logger.info("sequence follow-up %s: finance opt-out — dropping", public_id)
        return

    # A task can outlive its Deal (reply, manual close, stale sweep). Never
    # message a sequence that is already terminal.
    if deal.state != ProfileState.CONNECTED.value:
        logger.info(
            "sequence follow-up %s: deal is %s — dropping task", public_id, deal.state,
        )
        return

    # Batched campaigns only speak during their dedicated message hour. Once
    # that hour has ended for today, fall through and send: waiting for
    # tomorrow's window would move the step a whole calendar day.
    if campaign.send_window == Campaign.SendWindow.MESSAGE_HOUR:
        wait = seconds_until_message_window()
        if wait > 0 and not message_window_closed_for_today():
            enqueue_follow_up(campaign_id, public_id, delay_seconds=wait)
            return

    if not session.linkedin_profile.can_execute(
        ActionLog.ActionType.FOLLOW_UP, campaign=campaign,
    ):
        enqueue_follow_up(campaign_id, public_id, delay_seconds=3600)
        return

    # send_raw_message navigates by URN. Imported sequence leads are
    # url-only, so resolve the URN on first touch.
    try:
        deal.lead.get_urn(session)
    except LoginFailedError:
        raise
    except Exception:
        logger.exception("sequence follow-up: could not resolve URN for %s", public_id)
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
        return

    try:
        sync_conversation(session, public_id)
    except LoginFailedError:
        raise
    except Exception:
        logger.exception("sequence follow-up: chat sync failed for %s", public_id)

    summary = dict(deal.profile_summary or {})
    event_type = summary.get("seq_event_type") or ""
    started_raw = summary.get("seq_started_at")

    if not started_raw:
        # Deals created before the sequence keys existed: reconstruct the
        # anchor from chat history (or the Deal creation time) and continue
        # from however many messages already went out.
        outgoing = [m for m in _load_messages(deal) if m.is_outgoing]
        started = outgoing[0].creation_date if outgoing else deal.creation_date
        summary.setdefault("seq_msg_index", max(len(outgoing) - 1, 0))
        summary["seq_started_at"] = started.isoformat()
        deal.profile_summary = summary
        deal.save(update_fields=["profile_summary"])
    else:
        started = datetime.fromisoformat(started_raw)
        if timezone.is_naive(started):
            started = timezone.make_aware(started)

    # Only replies after this sequence started count. A lead's history can
    # hold replies to earlier campaigns (connect, discovery); treating those
    # as a response ended the sequence on day zero.
    if any(
        not message.is_outgoing
        and message.creation_date is not None
        and message.creation_date > started
        for message in _load_messages(deal)
    ):
        # A reply means the lead is talking. Hand the thread to the LLM agent
        # instead of closing it: the agent answers their message and makes the
        # ask. Closing here threw away every warm reply the sequence produced.
        hand_off_to_agent(deal)
        return

    messages = get_sequence_messages(campaign, event_type)
    if not messages:
        # Unknown event type (LinkedIn's Education cards, for instance): the
        # card's own suggested text already went out, but there are no
        # sequence nudges to send. Close without claiming "unresponsive".
        set_profile_state(
            session, public_id, ProfileState.COMPLETED.value,
            outcome=Outcome.UNKNOWN, reason="No sequence for event type",
        )
        return

    index = int(summary.get("seq_msg_index", 0))
    next_index = index + 1
    if next_index >= len(messages) or next_index >= len(SEQUENCE_INTERVALS):
        set_profile_state(
            session, public_id, ProfileState.COMPLETED.value,
            outcome=Outcome.UNRESPONSIVE, reason="Sequence exhausted",
        )
        return

    due_at = started + timedelta(days=SEQUENCE_INTERVALS[next_index])
    remaining = (due_at - timezone.now()).total_seconds()
    if remaining > 0:
        enqueue_follow_up(campaign_id, public_id, delay_seconds=remaining)
        return

    message = render_message(
        messages[next_index],
        name=_display_name(deal),
        link=campaign.booking_link or "",
    )
    if not message:
        logger.warning(
            "sequence follow-up %s: [Link] unresolved — set Campaign.booking_link",
            public_id,
        )
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
        return

    if not send_raw_message(session, deal_to_send_profile(deal), message):
        enqueue_follow_up(campaign_id, public_id, delay_seconds=24 * 3600)
        return

    session.linkedin_profile.record_action(ActionLog.ActionType.FOLLOW_UP, campaign)
    summary["seq_msg_index"] = next_index
    deal.profile_summary = summary
    deal.save(update_fields=["profile_summary"])

    enqueue_follow_up(
        campaign_id, public_id,
        delay_seconds=_delay_to_next_step(started, next_index),
    )