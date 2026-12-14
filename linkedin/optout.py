# linkedin/optout.py
"""Permanent finance opt-out.

A lead who explicitly says they do not want to discuss personal finance must
never receive finance follow-up, sequence, or connect outreach again; Catch Up
still sends a greeting-only event wish plus a light referral line (no survey, no
sequence). Detection runs on newly synced inbound messages; the flag lives on
``Lead`` so every send path can check it cheaply.
"""
from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

# First-person refusal + a personal-finance object. Deliberately narrow: a
# mention of "finance" in a third-party or engineering context must not match
# ("cost is an engineering concern, not just a finance one").
_REFUSAL_PATTERNS = (
    # "I'm not looking to discuss my personal income or financial situation"
    re.compile(
        r"\b(?:i|i'm|im|we|we're|my|our)\b.{0,40}"
        r"\b(?:don'?t|do\s+not|dont|not|never|prefer\s+not|would\s+rather\s+not)\b.{0,40}"
        r"\b(?:discuss|talk\s+about|speak\s+about|share|disclose)\b.{0,40}"
        r"\b(?:finance|finances|financial|money|income|investment|investments|wealth|retirement|budget)\b",
        re.IGNORECASE,
    ),
    # "not looking for any financial planning now" / "not interested in financial advice"
    re.compile(
        r"\b(?:not|never)\b.{0,30}"
        r"\b(?:looking|interested)\b.{0,20}\b(?:for|in)\b.{0,30}"
        r"\b(?:financial|finance|investment)\b.{0,20}"
        r"\b(?:planning|advice|services|help|products)\b",
        re.IGNORECASE,
    ),
    # "I am not doing any financial planning right now"
    re.compile(
        r"\b(?:i|we|i'm|im)\b.{0,30}\b(?:not|never)\b.{0,30}"
        r"\b(?:doing|taking|seeking|pursuing)\b.{0,30}"
        r"\b(?:financial|finance|investment)\b.{0,20}\b(?:planning|advice|services)\b",
        re.IGNORECASE,
    ),
    # "keep my financial planning private"
    re.compile(
        r"\b(?:keep|keeping)\b.{0,30}\b(?:my|our)\b.{0,30}"
        r"\b(?:finances|financial\s+planning|financial\s+matters|income)\b.{0,30}"
        r"\b(?:private|to\s+myself|out\s+of)\b",
        re.IGNORECASE,
    ),
    # "stop messaging me about money"
    re.compile(
        r"\bstop\b.{0,30}\b(?:messaging|sending|texting|contacting|pitching)\b.{0,40}"
        r"\b(?:finance|financial|money|investment|wealth)\b",
        re.IGNORECASE,
    ),
    # "no more finance talk" / "no financial advice"
    re.compile(
        r"\bno\s+(?:more\s+)?(?:finance|financial|money|investment)\s+"
        r"(?:talk|chat|discussion|messages?|advice)\b",
        re.IGNORECASE,
    ),
    # "don't want any financial advice"
    re.compile(
        r"\b(?:don'?t|do\s+not|dont)\b.{0,20}\b(?:want|wish)\b.{0,20}"
        r"\b(?:any\s+)?(?:financial|finance|investment)\s+(?:advice|help|services|planning)\b",
        re.IGNORECASE,
    ),
    # Explicit unsubscribe language.
    re.compile(
        r"\bunsubscribe\b|\bopt\s+me\s+out\b|\bremove\s+me\s+from\b",
        re.IGNORECASE,
    ),
    # "I already have a financial advisor / planner / manager."
    re.compile(
        r"\b(?:i|we)\b.{0,30}\b(?:already\s+)?(?:have|got|work\s+with|use)\b.{0,30}"
        r"\b(?:a\s+|an\s+)?(?:financial|finance|investment|wealth|retirement|tax)\s+"
        r"(?:advisor|adviser|planner|manager|consultant|coach)\b",
        re.IGNORECASE,
    ),
    # "My finances are taken care of / sorted / managed / in order."
    re.compile(
        r"\b(?:my|our)\b.{0,40}"
        r"\b(?:finances?|financial\s+(?:planning|matters|affairs|situation)|money|investments?|retirement)\b"
        r".{0,40}\b(?:taken\s+care\s+of|sorted|managed|handled|in\s+order|under\s+control|all\s+set|looked\s+after)\b",
        re.IGNORECASE,
    ),
    # "I have someone who handles my finances."
    re.compile(
        r"\b(?:have|got)\s+(?:someone|somebody|a\s+person|people|professionals?)\b"
        r".{0,40}\b(?:handles?|manages?|takes?\s+care\s+of|looks?\s+after)\b.{0,30}"
        r"\b(?:finances?|financial|money|investments?|retirement)\b",
        re.IGNORECASE,
    ),
    # "I don't need any help" / "I don't need financial advice."
    re.compile(
        r"\b(?:don'?t|do\s+not|dont)\b.{0,25}\b(?:need|require|want)\b.{0,25}"
        r"\b(?:any\s+)?(?:help|advice|assistance)\b"
        r"(?:.{0,40}\b(?:financ|money|investment|retirement|wealth)\w*)?",
        re.IGNORECASE,
    ),
    # "No need for financial help" / "financial advice is not required."
    re.compile(
        r"\b(?:no\s+need|not\s+required|not\s+needed|no\s+thanks)\b.{0,40}"
        r"\b(?:financ\w*|money|investment\w*|retirement|wealth)\b",
        re.IGNORECASE,
    ),
    # "I'm all set financially" / "I'm good on the financial side."
    re.compile(
        r"\b(?:i'?m|i\s+am|we'?re|we\s+are)\b.{0,25}\b(?:all\s+set|good|fine|covered)\b.{0,40}"
        r"\b(?:financ\w*|money|investment\w*|retirement|wealth)\b",
        re.IGNORECASE,
    ),
)


def guard_enabled() -> bool:
    from linkedin.conf import FINANCE_OPTOUT_GUARD_ENABLED

    return FINANCE_OPTOUT_GUARD_ENABLED


def is_finance_optout(text: str) -> bool:
    """True when *text* is an explicit personal-finance refusal."""
    if not text:
        return False
    return any(pattern.search(text) for pattern in _REFUSAL_PATTERNS)


# Our own reply that closes the door: when the operator sends this phrase in a
# manual reply, the lead is treated as opted out and never contacted again.
OPTOUT_CODEWORD = "best of luck in your finances"
_OPTOUT_CODEWORD_RE = re.compile(
    r"\bbest\s+of\s+luck\s+(?:in|with)\s+your\s+finances?\b",
    re.IGNORECASE,
)


def is_optout_codeword(text: str) -> bool:
    """True when *text* is the operator's opt-out codeword reply."""
    if not text:
        return False
    return bool(_OPTOUT_CODEWORD_RE.search(text))


def is_finance_opted_out(public_identifier: str) -> bool:
    """Cheap indexed check used by every send path."""
    if not public_identifier or not guard_enabled():
        return False
    from crm.models import Lead

    return Lead.objects.filter(
        public_identifier=public_identifier,
        finance_opt_out=True,
    ).exists()


def close_opted_out_deals(lead) -> int:
    """Close every non-terminal Deal for *lead* as COMPLETED / opted_out."""
    from django.utils import timezone

    from crm.models import Deal, Outcome
    from linkedin.enums import ProfileState

    now = timezone.now()
    terminal = (ProfileState.COMPLETED.value, ProfileState.FAILED.value)

    updated = Deal.objects.filter(lead=lead).exclude(state__in=terminal).update(
        state=ProfileState.COMPLETED.value,
        outcome=Outcome.OPTED_OUT,
        reason="Finance opt-out",
        update_date=now,
    )
    # A completed thread that ended in a refusal is not a positive training
    # example. Failed deals keep their outcome (wrong_fit stays a negative).
    updated += Deal.objects.filter(
        lead=lead, state=ProfileState.COMPLETED.value,
    ).exclude(outcome=Outcome.OPTED_OUT).update(
        outcome=Outcome.OPTED_OUT,
        reason="Finance opt-out",
        update_date=now,
    )
    if updated:
        logger.info(
            "Closed %d Deal(s) for opted-out %s",
            updated, lead.public_identifier,
        )
    return updated


def mark_finance_optout(
    lead,
    reason: str = "",
    evidence: str = "",
    source: str = "auto",
) -> bool:
    """Persist a permanent finance opt-out and close active Deals.

    Idempotent: returns False when the lead was already flagged.
    """
    if not guard_enabled():
        return False

    from django.utils import timezone

    if lead.finance_opt_out:
        close_opted_out_deals(lead)
        return False

    lead.finance_opt_out = True
    lead.finance_opt_out_at = timezone.now()
    lead.finance_opt_out_reason = (reason or "Explicit finance opt-out").strip()
    lead.save(update_fields=[
        "finance_opt_out", "finance_opt_out_at", "finance_opt_out_reason",
    ])
    close_opted_out_deals(lead)
    logger.warning(
        "Finance opt-out recorded for %s (%s): %s",
        lead.public_identifier, source, (evidence or reason)[:200],
    )
    return True


def enforce_finance_optout(lead) -> bool:
    """Return True when *lead* is opted out, closing any surviving Deal."""
    if lead is None or not guard_enabled() or not lead.finance_opt_out:
        return False
    close_opted_out_deals(lead)
    return True


def scan_messages_for_optouts(apply: bool = True) -> tuple[int, int]:
    """Scan stored messages for opt-out signals in both directions.

    Inbound messages are checked for refusal language; outgoing messages are
    checked for the operator's codeword reply. Returns
    ``(matched_messages, newly_applied_leads)``. Idempotent: leads already
    flagged are skipped, so it is safe to run on every daemon start.

    Only messages already synced into ``ChatMessage`` are covered. New messages
    are also checked live at chat-sync time; this sweep catches messages synced
    before a pattern was added or while no follow-up ran.
    """
    from django.contrib.contenttypes.models import ContentType

    from chat.models import ChatMessage
    from crm.models import Lead

    ct = ContentType.objects.get_for_model(Lead)
    leads = {
        lead.pk: lead
        for lead in Lead.objects.filter(finance_opt_out=False)
    }
    if not leads:
        return 0, 0

    matched = 0
    applied = 0
    applied_leads: set[int] = set()

    messages = (
        ChatMessage.objects.filter(content_type=ct)
        .order_by("creation_date")
        .iterator()
    )
    for message in messages:
        lead = leads.get(message.object_id)
        if lead is None:
            continue
        body = message.content or ""
        if message.is_outgoing:
            hit = is_optout_codeword(body)
            reason = "Opt-out codeword sent"
            source = "optout_codeword"
        else:
            hit = is_finance_optout(body)
            reason = "Daily inbound opt-out sweep"
            source = "daily_sweep"
        if not hit:
            continue
        matched += 1
        if apply and lead.pk not in applied_leads:
            if mark_finance_optout(
                lead,
                reason=reason,
                evidence=body,
                source=source,
            ):
                applied += 1
            applied_leads.add(lead.pk)

    return matched, applied
