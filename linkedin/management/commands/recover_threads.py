"""Re-open sequence threads that were closed on the lead's own reply.

    .venv/bin/python manage.py recover_threads --dry-run
    .venv/bin/python manage.py recover_threads

The old sequence engine closed a Deal as COMPLETED/unknown the moment a lead
replied, so the reply was never answered. Every matching thread here is a warm
conversation whose last message came from the lead. The command moves those
Deals back to CONNECTED, marks them as handed off to the follow-up agent, and
queues one agent turn per thread, spaced so the batch does not burst.
"""
from __future__ import annotations

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand

from chat.models import ChatMessage
from crm.models import Deal, Lead
from linkedin.enums import ProfileState
from linkedin.tasks.sequence import hand_off_to_agent

# Reasons written by the old "reply closes the deal" behaviour.
REPLY_REASONS = ("Replied to sequence", "Replied to catch-up")
SPACING_SECONDS = 90
RECOVERY_REASON = "Recovered: reply was never answered"


class Command(BaseCommand):
    help = "Queue one follow-up agent turn for threads closed on a lead reply."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--limit", type=int, default=0)
        parser.add_argument("--campaign", type=int, default=None)

    def handle(self, *args, **options):
        ct = ContentType.objects.get_for_model(Lead)
        qs = (
            Deal.objects.filter(
                state=ProfileState.COMPLETED.value,
                reason__in=REPLY_REASONS,
            )
            .select_related("lead", "campaign")
            .order_by("pk")
        )
        if options["campaign"]:
            qs = qs.filter(campaign_id=options["campaign"])

        candidates = []
        for deal in qs:
            last = (
                ChatMessage.objects.filter(content_type=ct, object_id=deal.lead_id)
                .order_by("-creation_date", "-pk")
                .first()
            )
            if last is not None and not last.is_outgoing:
                candidates.append(deal)

        if options["limit"]:
            candidates = candidates[: options["limit"]]

        if not candidates:
            self.stdout.write("No unanswered threads found.")
            return

        if options["dry_run"]:
            self.stdout.write(f"{len(candidates)} thread(s) would be re-opened:")
            for deal in candidates:
                self.stdout.write(
                    f"  {deal.campaign.name}: {deal.lead.public_identifier} ({deal.reason})"
                )
            return

        for index, deal in enumerate(candidates):
            deal.state = ProfileState.CONNECTED.value
            deal.outcome = ""
            deal.reason = RECOVERY_REASON
            deal.save(update_fields=["state", "outcome", "reason"])
            hand_off_to_agent(deal, delay_seconds=index * SPACING_SECONDS)

        self.stdout.write(
            self.style.SUCCESS(
                f"Re-opened {len(candidates)} thread(s) for the follow-up agent."
            )
        )
