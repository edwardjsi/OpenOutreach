# linkedin/management/commands/seed_search_keywords.py
"""Seed broad engineering-role search keywords for discovery campaigns."""
from __future__ import annotations

from django.core.management.base import BaseCommand


class Command(BaseCommand):
    help = (
        "Add the broad engineering-role keyword set to every discovery "
        "campaign. Idempotent: existing keywords are left untouched."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--campaign",
            type=int,
            default=None,
            help="Limit to one campaign id (default: every discovery campaign).",
        )
        parser.add_argument(
            "--reset",
            action="store_true",
            help="Mark every keyword unused so the pipeline consumes them again.",
        )

    def handle(self, *args, **options):
        from linkedin.models import Campaign, SearchKeyword
        from linkedin.pipeline.search_keywords import ROLE_KEYWORDS

        campaigns = Campaign.objects.filter(kind=Campaign.Kind.DISCOVERY)
        if options["campaign"]:
            campaigns = campaigns.filter(pk=options["campaign"])

        if not campaigns.exists():
            self.stdout.write(self.style.WARNING("No discovery campaigns found"))
            return

        for campaign in campaigns:
            if options["reset"]:
                reset = SearchKeyword.objects.filter(campaign=campaign).update(
                    used=False, used_at=None,
                )
            else:
                reset = 0

            existing = set(
                SearchKeyword.objects.filter(campaign=campaign)
                .values_list("keyword", flat=True)
            )
            created = [
                SearchKeyword(campaign=campaign, keyword=keyword)
                for keyword in ROLE_KEYWORDS
                if keyword not in existing
            ]
            SearchKeyword.objects.bulk_create(created)

            self.stdout.write(
                self.style.SUCCESS(
                    f"{campaign}: +{len(created)} keyword(s) "
                    f"({len(existing)} existing), reset {reset}"
                )
            )
