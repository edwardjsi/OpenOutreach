"""Import LinkedIn profile URLs as recipients for a SEQUENCE campaign."""
from __future__ import annotations

import logging
import re

from linkedin.enums import ProfileState
from linkedin.url_utils import public_id_to_url, url_to_public_id

logger = logging.getLogger(__name__)

_URL = re.compile(
    r"https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[^\s,|;]+",
    re.IGNORECASE,
)
_TRIM = " \t,|;-"


def parse_contacts(text: str) -> list[tuple[str, str]]:
    """Parse ``[Name, ]URL`` lines into ``(public_id, name)`` pairs.

    Accepted shapes::

        https://www.linkedin.com/in/jane-doe/
        Jane Doe, https://www.linkedin.com/in/jane-doe/
        Jane Doe | https://www.linkedin.com/in/jane-doe/

    Blank lines, lines without a profile URL, and duplicate public IDs
    are skipped. Names are optional.
    """
    contacts: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        match = _URL.search(line)
        if not match:
            logger.warning("Skipping line without a LinkedIn profile URL: %s", line)
            continue
        url = match.group(0).rstrip(".,;:)")
        public_id = url_to_public_id(url)
        if not public_id:
            logger.warning("Skipping invalid LinkedIn URL: %s", match.group(0))
            continue
        name = line[: match.start()].strip(_TRIM).strip()
        contacts.setdefault(public_id, name)
    return list(contacts.items())


def create_sequence_deals(campaign, contacts, *, skip_engaged: bool = True) -> dict:
    """Create url-only Leads + READY_TO_MESSAGE Deals for *contacts*.

    A contact already in *campaign* is counted as ``existing``. When
    *skip_engaged* is true, a contact with a non-FAILED Deal in another
    campaign is counted as ``engaged`` and left alone — no double-messaging.
    """
    from crm.models import Deal, Lead

    created = existing = engaged = 0
    for public_id, name in contacts:
        if Deal.objects.filter(lead__public_identifier=public_id, campaign=campaign).exists():
            existing += 1
            continue
        if skip_engaged and (
            Deal.objects.filter(lead__public_identifier=public_id)
            .exclude(campaign=campaign)
            .exclude(state=ProfileState.FAILED)
            .exists()
        ):
            engaged += 1
            logger.info("%s is already in another campaign — skipping", public_id)
            continue

        lead, _ = Lead.objects.get_or_create(
            public_identifier=public_id,
            defaults={"linkedin_url": public_id_to_url(public_id)},
        )
        Deal.objects.create(
            lead=lead,
            campaign=campaign,
            state=ProfileState.READY_TO_MESSAGE,
            profile_summary={"seq_name": name} if name else None,
        )
        created += 1

    return {"created": created, "existing": existing, "engaged": engaged}