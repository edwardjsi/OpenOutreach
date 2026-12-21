# linkedin/unfollow.py
"""Accepted-connection tracking and unfollow suppression.

A lead who unfollows is flagged ``Lead.unfollowed_no_contact=True``:
outreach, follow-ups, intros, sequences, and discovery/connect pools skip
them, while Catch Up still sends a greeting-only event wish (no survey, no
sequence) — matching ``finance_opt_out``.
"""
from __future__ import annotations

import logging
import re

from django.utils import timezone

from linkedin.url_utils import url_to_public_id

logger = logging.getLogger(__name__)

_ENCRYPTED_MEMBER_ID = re.compile(r"(ACoA[A-Za-z0-9_-]+)")


def extract_member_id(value: str) -> str:
    """Return the normalized member token from a URN or LinkedIn URL.

    LinkedIn's followers page uses encrypted ``/in/ACoAA...`` URLs while
    ``Lead.urn`` holds ``urn:li:fsd_profile:ACoAA...``. Extracting the
    ``ACoA...`` suffix lets both formats match reliably. Falls back to the
    lowercased vanity slug or raw stripped string.
    """
    raw = (value or "").strip()
    if not raw:
        return ""
    match = _ENCRYPTED_MEMBER_ID.search(raw)
    if match:
        return match.group(1)
    if "/in/" in raw:
        slug = url_to_public_id(raw)
        if slug:
            return slug.lower()
    if ":" in raw:
        return raw.rsplit(":", 1)[-1].strip()
    return raw.lower()


def is_unfollowed_no_contact(public_identifier: str) -> bool:
    """Cheap indexed check used by every send path."""
    if not public_identifier:
        return False
    from crm.models import Lead

    return Lead.objects.filter(
        public_identifier=public_identifier,
        unfollowed_no_contact=True,
    ).exists()


def close_unfollowed_deals(lead) -> int:
    """Close every non-terminal Deal for *lead* as COMPLETED / unfollowed."""
    from crm.models import Deal, Outcome
    from linkedin.enums import ProfileState

    now = timezone.now()
    terminal = (ProfileState.COMPLETED.value, ProfileState.FAILED.value)

    updated = Deal.objects.filter(lead=lead).exclude(state__in=terminal).update(
        state=ProfileState.COMPLETED.value,
        outcome=Outcome.UNFOLLOWED,
        reason="Unfollowed — no contact",
        update_date=now,
    )
    if updated:
        logger.info(
            "Closed %d Deal(s) for unfollowed %s",
            updated, lead.public_identifier,
        )
    return updated


def mark_unfollowed(lead, reason: str = "") -> bool:
    """Flag *lead* as unfollowed / no-contact and close active Deals.

    Idempotent: returns False when the lead was already flagged.
    """
    if lead.unfollowed_no_contact:
        close_unfollowed_deals(lead)
        return False

    lead.unfollowed_no_contact = True
    lead.unfollowed_at = timezone.now()
    lead.unfollowed_reason = (reason or "Unfollowed").strip()
    lead.save(update_fields=[
        "unfollowed_no_contact", "unfollowed_at", "unfollowed_reason",
    ])
    close_unfollowed_deals(lead)
    logger.warning(
        "Unfollowed / no-contact recorded for %s: %s",
        lead.public_identifier, lead.unfollowed_reason[:200],
    )
    return True


def enforce_unfollowed(lead) -> bool:
    """Return True when *lead* is unfollowed, closing any surviving Deal."""
    if lead is None or not lead.unfollowed_no_contact:
        return False
    close_unfollowed_deals(lead)
    return True


def reconcile_followers(
    scanned_refs: list[str],
    *,
    reported_total: int | None = None,
    min_coverage: float = 0.95,
    apply: bool = False,
    force: bool = False,
) -> dict:
    """Compare accepted connections against a followers scan.

    Safety rules to prevent false blacklists:
    - Refuses an empty scan.
    - When *reported_total* is known and ``force`` is False, refuses scans
      covering less than *min_coverage* of the reported total.
    - Skips leads without a cached ``urn`` when the scan only exposes
      encrypted ``ACoA...`` tokens (so vanity-slug-only rows are not falsely
      flagged).
    """
    from crm.models import Lead

    seen_ids = {
        tok for ref in scanned_refs if (tok := extract_member_id(ref))
    }
    if not seen_ids:
        raise ValueError("Followers scan is empty — aborting without flagging anyone.")
    if (
        not force
        and reported_total
        and len(seen_ids) < reported_total * min_coverage
    ):
        raise ValueError(
            f"Incomplete followers scan: {len(seen_ids)}/{reported_total} "
            f"(< {min_coverage:.0%} threshold). Aborting without flagging anyone."
        )

    encrypted_only = all(tok.startswith("ACoA") for tok in seen_ids)
    candidates = list(
        Lead.objects.filter(
            connected_at__isnull=False,
            unfollowed_no_contact=False,
        ).order_by("public_identifier")
    )

    still_following = 0
    skipped_no_urn = 0
    missing_leads = []

    for lead in candidates:
        urn_token = extract_member_id(lead.urn or "")
        slug_token = (lead.public_identifier or "").strip().lower()

        if (urn_token and urn_token in seen_ids) or (slug_token and slug_token in seen_ids):
            still_following += 1
            continue

        if encrypted_only and not urn_token:
            skipped_no_urn += 1
            continue

        missing_leads.append(lead)

    flagged = 0
    if apply:
        reason = f"Missing from full followers scan {timezone.localdate().isoformat()}"
        for lead in missing_leads:
            if mark_unfollowed(lead, reason=reason):
                flagged += 1

    return {
        "scanned": len(seen_ids),
        "reported_total": reported_total,
        "candidates": len(candidates),
        "still_following": still_following,
        "skipped_no_urn": skipped_no_urn,
        "missing": missing_leads,
        "flagged": flagged,
    }
