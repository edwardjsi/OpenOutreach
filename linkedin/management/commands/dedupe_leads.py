"""Merge duplicate Lead rows that resolve to the same LinkedIn profile URN.

    .venv/bin/python manage.py dedupe_leads --dry-run
    .venv/bin/python manage.py dedupe_leads

A Lead row created from a LinkedIn slug alias (for example the short vanity
URL on a Catch Up card) can coexist with an older row that already owns the
same member URN under a different slug. Live scraping exposes the collision;
the daemon merges it on first URN resolution (`Lead.get_profile`), and this
command sweeps Leads that are still missing a URN without waiting for a task.
"""
from __future__ import annotations

from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Resolve missing Lead URNs and merge rows that share a LinkedIn profile."

    def add_arguments(self, parser):
        parser.add_argument(
            "--handle", default=None,
            help="Django username (default: first active profile).",
        )
        parser.add_argument(
            "--dry-run", action="store_true",
            help="Report collisions without merging.",
        )

    def handle(self, *args, **options):
        from crm.models import Lead
        from linkedin.api.client import PlaywrightLinkedinAPI
        from linkedin.browser.registry import get_or_create_session, resolve_profile
        from linkedin.db.leads import merge_leads
        from linkedin.exceptions import ProfileInaccessibleError

        profile = resolve_profile(options["handle"])
        if profile is None:
            raise CommandError("No active LinkedInProfile found.")

        leads = list(Lead.objects.filter(urn__isnull=True).order_by("pk"))
        if not leads:
            self.stdout.write("No Leads with a missing URN.")
            return

        session = get_or_create_session(profile)
        session.ensure_browser()
        api = PlaywrightLinkedinAPI(session=session)

        merged = cached = 0
        for lead in leads:
            try:
                profile_dict, _raw = api.get_profile(
                    public_identifier=lead.public_identifier,
                )
            except ProfileInaccessibleError:
                self.stderr.write(
                    f"  skip {lead.public_identifier}: profile inaccessible"
                )
                continue
            urn = (profile_dict or {}).get("urn") or None
            if not urn:
                self.stderr.write(
                    f"  skip {lead.public_identifier}: no URN returned"
                )
                continue

            owner = Lead.objects.filter(urn=urn).exclude(pk=lead.pk).first()
            if owner is None:
                if options["dry_run"]:
                    self.stdout.write(
                        f"  {lead.public_identifier}: would cache URN {urn}"
                    )
                else:
                    lead.urn = urn
                    lead.save(update_fields=["urn"])
                    cached += 1
                continue

            owner_deals = owner.deal_set.count()
            if options["dry_run"]:
                self.stdout.write(
                    f"  would merge {owner.public_identifier} "
                    f"(Deals: {owner_deals}) into {lead.public_identifier} "
                    f"— URN {urn}"
                )
                continue

            merge_leads(keep=lead, drop=owner)
            merged += 1
            self.stdout.write(
                f"  merged {owner.public_identifier} into "
                f"{lead.public_identifier} (Deals moved: {owner_deals})"
            )

        if options["dry_run"]:
            self.stdout.write("Dry run — nothing changed.")
        else:
            self.stdout.write(self.style.SUCCESS(
                f"Merged {merged} duplicate(s), cached {cached} missing URN(s)."
            ))
