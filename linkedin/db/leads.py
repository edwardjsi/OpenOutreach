import logging
import random
import time
from typing import Dict, Any, Optional

from django.db import transaction

from linkedin.url_utils import url_to_public_id, public_id_to_url
from linkedin.enums import ProfileState
from linkedin.exceptions import LoginFailedError

logger = logging.getLogger(__name__)


def lead_exists(url: str) -> bool:
    """Check if Lead already exists for this LinkedIn URL."""
    from crm.models import Lead

    pid = url_to_public_id(url)
    if not pid:
        return False
    return Lead.objects.filter(public_identifier=pid).exists()


def create_enriched_lead(session, url: str, profile: Dict[str, Any]) -> Optional[int]:
    """Create Lead with full profile data and embedding.

    Returns lead PK or None if exists.
    Does NOT create Deal — that comes at qualification.
    """
    from crm.models import Lead

    # Use canonical public_identifier from Voyager response when available.
    canonical_pid = profile.get("public_identifier")
    public_id = canonical_pid or url_to_public_id(url)
    clean_url = public_id_to_url(public_id)

    urn = profile.get("urn") or None

    with transaction.atomic():
        if Lead.objects.filter(public_identifier=public_id).exists():
            return None
        if urn and Lead.objects.filter(urn=urn).exists():
            logger.info(
                "Lead with URN %s already exists — skipping duplicate %s",
                urn, public_id,
            )
            return None
        lead = Lead.objects.create(linkedin_url=clean_url, public_identifier=public_id)
        _cache_urn_from_profile(lead, profile)

    lead.embed_from_profile(profile)

    logger.debug("Created enriched lead for %s (pk=%d)", public_id, lead.pk)
    return lead.pk


@transaction.atomic
def promote_lead_to_deal(session, public_id: str, reason: str = ""):
    """Create a QUALIFIED Deal for a Lead.

    Returns the Deal.
    """
    from crm.models import Lead, Deal

    lead = Lead.objects.filter(public_identifier=public_id).first()
    if not lead:
        raise ValueError(f"No Lead for {public_id}")

    deal = Deal.objects.create(
        lead=lead,
        campaign=session.campaign,
        state=ProfileState.QUALIFIED,
        reason=reason,
    )

    from termcolor import colored
    logger.info("%s %s", public_id, colored("QUALIFIED", "green", attrs=["bold"]))
    return deal


def get_leads_for_qualification(session) -> list:
    """Leads eligible for qualification in the current campaign.

    Returns profile dicts for leads that are not permanently disqualified
    and have no Deal in this campaign.
    """
    from crm.models import Lead

    leads = Lead.objects.filter(
        disqualified=False,
        finance_opt_out=False,
        unfollowed_no_contact=False,
    ).exclude(
        deal__campaign=session.campaign,
    )

    return [lead.to_profile_dict() for lead in leads]


def update_lead_slug(old_public_id: str, new_public_id: str):
    """Update a Lead after LinkedIn redirected its vanity URL."""
    from crm.models import Lead

    new_url = public_id_to_url(new_public_id)
    updated = Lead.objects.filter(public_identifier=old_public_id).update(
        public_identifier=new_public_id,
        linkedin_url=new_url,
    )
    if updated:
        logger.info("Lead slug updated: %s → %s", old_public_id, new_public_id)
    return updated


_DEAL_PROGRESS_RANK = {
    ProfileState.FAILED.value: 0,
    ProfileState.COMPLETED.value: 1,
    ProfileState.QUALIFIED.value: 2,
    ProfileState.READY_TO_CONNECT.value: 3,
    ProfileState.READY_TO_MESSAGE.value: 3,
    ProfileState.PENDING.value: 4,
    ProfileState.CONNECTED.value: 5,
}


def _repoint_pending_tasks(old_public_id: str, new_public_id: str) -> None:
    """Rewrite PENDING task lookups from a merged lead slug to the survivor.

    Tasks carry the lead slug in ``payload['public_id']``. When the old row is
    deleted those tasks must follow the surviving row; if the survivor already
    has an equivalent PENDING task, the duplicate is dropped so the handler
    cannot run twice.
    """
    from linkedin.models import Task

    if not old_public_id or not new_public_id or old_public_id == new_public_id:
        return

    pending = list(Task.objects.filter(status=Task.Status.PENDING))
    seen = {
        (t.task_type, (t.payload or {}).get("campaign_id"), new_public_id)
        for t in pending
        if (t.payload or {}).get("public_id") == new_public_id
    }
    for task in pending:
        payload = dict(task.payload or {})
        if payload.get("public_id") != old_public_id:
            continue
        payload["public_id"] = new_public_id
        key = (task.task_type, payload.get("campaign_id"), new_public_id)
        if key in seen:
            task.delete()
            continue
        task.payload = payload
        task.save(update_fields=["payload"])
        seen.add(key)


@transaction.atomic
def merge_leads(keep, drop):
    """Merge duplicate Lead *drop* into *keep* and delete *drop*.

    Used when a live scrape proves both rows are the same LinkedIn member (the
    scraped URN is already owned by *drop*). *keep* survives: its
    ``public_identifier``/``linkedin_url`` stay because Deals and queued Task
    payloads key on the public identifier. The URN, embedding, flags, Deals,
    ChatMessages and pending task payloads from *drop* move onto *keep* first,
    then *drop* is deleted.
    """
    from django.contrib.contenttypes.models import ContentType

    from chat.models import ChatMessage
    from crm.models import Deal, Lead
    from linkedin.models import LinkedInProfile

    if keep.pk == drop.pk:
        return keep
    if drop.urn and keep.urn and drop.urn != keep.urn:
        raise ValueError(
            f"Cannot merge Lead {drop.pk} into {keep.pk}: "
            f"different URNs ({drop.urn} vs {keep.urn})"
        )

    fields = []
    if drop.urn and keep.urn != drop.urn:
        # The URN column is unique: release it from the doomed row before
        # writing it on the survivor.
        Lead.objects.filter(pk=drop.pk).update(urn=None)
        keep.urn = drop.urn
        fields.append("urn")
    if keep.embedding is None and drop.embedding is not None:
        keep.embedding = drop.embedding
        fields.append("embedding")
    if drop.disqualified and not keep.disqualified:
        keep.disqualified = True
        fields.append("disqualified")
    if drop.finance_opt_out and not keep.finance_opt_out:
        keep.finance_opt_out = True
        keep.finance_opt_out_at = drop.finance_opt_out_at
        keep.finance_opt_out_reason = drop.finance_opt_out_reason
        fields.extend(["finance_opt_out", "finance_opt_out_at", "finance_opt_out_reason"])
    elif (
        drop.finance_opt_out
        and keep.finance_opt_out
        and drop.finance_opt_out_at
        and (keep.finance_opt_out_at is None or drop.finance_opt_out_at < keep.finance_opt_out_at)
    ):
        keep.finance_opt_out_at = drop.finance_opt_out_at
        fields.append("finance_opt_out_at")
    if drop.connected_at and (keep.connected_at is None or drop.connected_at < keep.connected_at):
        keep.connected_at = drop.connected_at
        fields.append("connected_at")
    if drop.unfollowed_no_contact and not keep.unfollowed_no_contact:
        keep.unfollowed_no_contact = True
        keep.unfollowed_at = drop.unfollowed_at
        keep.unfollowed_reason = drop.unfollowed_reason
        fields.extend(["unfollowed_no_contact", "unfollowed_at", "unfollowed_reason"])
    elif (
        drop.unfollowed_no_contact
        and keep.unfollowed_no_contact
        and drop.unfollowed_at
        and (keep.unfollowed_at is None or drop.unfollowed_at < keep.unfollowed_at)
    ):
        keep.unfollowed_at = drop.unfollowed_at
        fields.append("unfollowed_at")
    if fields:
        keep.save(update_fields=fields)

    for deal in list(Deal.objects.filter(lead=drop)):
        conflict = Deal.objects.filter(lead=keep, campaign_id=deal.campaign_id).first()
        if conflict is None:
            deal.lead = keep
            deal.save(update_fields=["lead"])
            continue
        # Same member already has a Deal in this campaign: keep the more
        # advanced one rather than hitting unique_deal_per_campaign.
        drop_rank = _DEAL_PROGRESS_RANK.get(deal.state, 0)
        keep_rank = _DEAL_PROGRESS_RANK.get(conflict.state, 0)
        if drop_rank > keep_rank:
            logger.warning(
                "Merging %s into %s: keeping Deal %d (%s) over %d (%s)",
                drop.public_identifier, keep.public_identifier,
                deal.pk, deal.state, conflict.pk, conflict.state,
            )
            conflict.delete()
            deal.lead = keep
            deal.save(update_fields=["lead"])
        else:
            logger.warning(
                "Merging %s into %s: keeping Deal %d (%s) over %d (%s)",
                drop.public_identifier, keep.public_identifier,
                conflict.pk, conflict.state, deal.pk, deal.state,
            )
            deal.delete()

    lead_ct = ContentType.objects.get_for_model(Lead)
    ChatMessage.objects.filter(content_type=lead_ct, object_id=drop.pk).update(
        object_id=keep.pk,
    )
    LinkedInProfile.objects.filter(self_lead=drop).update(self_lead=keep)
    _repoint_pending_tasks(drop.public_identifier, keep.public_identifier)

    drop_pk = drop.pk
    drop.delete()
    logger.info(
        "Merged duplicate Lead %d (%s) into Lead %d (%s)",
        drop_pk, keep.public_identifier, keep.pk, keep.public_identifier,
    )
    return keep


def disqualify_lead(public_id: str):
    """Set Lead.disqualified = True (account-level, permanent, cross-campaign)."""
    from crm.models import Lead

    lead = Lead.objects.filter(public_identifier=public_id).first()
    if not lead:
        logger.warning("disqualify_lead: no Lead for %s", public_id)
        return
    lead.disqualified = True
    lead.save(update_fields=["disqualified"])


def discover_and_enrich(session, urls):
    """For each new URL, call Voyager API, create enriched Lead (with embedding).

    Skips URLs that already have a Lead, caps at enrich_max_per_page (DOM
    order — LinkedIn's own relevance), and pauses a human-ish
    [enrich_min_delay_seconds, enrich_max_delay_seconds] between scrapes.
    """
    from linkedin.api.client import PlaywrightLinkedinAPI
    from linkedin.conf import CAMPAIGN_CONFIG

    new_urls = [u for u in urls if not lead_exists(u)]
    if not new_urls:
        return

    max_per_page = CAMPAIGN_CONFIG["enrich_max_per_page"]
    if len(new_urls) > max_per_page:
        new_urls = new_urls[:max_per_page]

    logger.info("Discovered %d new profiles (%d total on page)", len(new_urls), len(urls))

    min_delay = CAMPAIGN_CONFIG["enrich_min_delay_seconds"]
    max_delay = CAMPAIGN_CONFIG["enrich_max_delay_seconds"]
    session.ensure_browser()
    api = PlaywrightLinkedinAPI(session=session)
    enriched = 0

    for url in new_urls:
        public_id = url_to_public_id(url)
        if not public_id:
            continue

        try:
            profile, _raw = api.get_profile(profile_url=url)
        except LoginFailedError:
            raise
        except Exception:
            logger.warning("Voyager API failed for %s — skipping", url)
            continue

        if not profile:
            logger.warning("Empty profile for %s — skipping", url)
            continue

        if create_enriched_lead(session, url, profile) is not None:
            enriched += 1

        time.sleep(random.uniform(min_delay, max_delay))

    logger.info("Enriched %d/%d new profiles", enriched, len(new_urls))


def _cache_urn_from_profile(lead, profile: Dict[str, Any]):
    """Promote ``profile['urn']`` onto the Lead row if not already cached.

    The only durable field we extract from a fresh scrape — everything
    else lives in memory for the lifetime of the caller's dict.
    """
    urn = profile.get("urn") or None
    if urn and lead.urn != urn:
        lead.urn = urn
        lead.save(update_fields=["urn"])
