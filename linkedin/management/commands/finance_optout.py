# linkedin/management/commands/finance_optout.py
"""Audit, apply, or add permanent finance opt-outs."""
from __future__ import annotations

from django.core.management.base import BaseCommand

from linkedin.optout import is_finance_optout


class Command(BaseCommand):
    help = "Audit or apply permanent finance opt-outs from inbound messages."

    def add_arguments(self, parser):
        parser.add_argument(
            "--scan", action="store_true",
            help="List inbound messages that explicitly refuse finance discussion.",
        )
        parser.add_argument(
            "--apply", action="store_true",
            help="Mark every matching lead and close their active Deals.",
        )
        parser.add_argument(
            "--add", metavar="PUBLIC_ID",
            help="Opt out one lead by public identifier.",
        )
        parser.add_argument(
            "--reason", default="",
            help="Reason recorded with --add.",
        )

    def handle(self, *args, **options):
        from crm.models import Lead

        if options["add"]:
            lead = Lead.objects.filter(public_identifier=options["add"]).first()
            if lead is None:
                self.stderr.write(f"No Lead for {options['add']}")
                return
            from linkedin.optout import mark_finance_optout

            mark_finance_optout(
                lead,
                reason=options["reason"] or "Manual opt-out",
                source="manual",
            )
            self.stdout.write(self.style.SUCCESS(
                f"Opted out {lead.public_identifier}"
            ))
            return

        if not options["scan"] and not options["apply"]:
            self.stderr.write("Pass --scan, --apply, or --add <public_id>.")
            return

        matches = self._scan()
        if not matches:
            self.stdout.write("No explicit finance opt-outs found.")
            return

        self.stdout.write(f"{len(matches)} matching message(s):")
        seen: set[int] = set()
        for lead, message, created in matches:
            if lead.pk not in seen:
                seen.add(lead.pk)
                self.stdout.write(
                    f"  {lead.public_identifier} "
                    f"(deals: {lead.deal_set.count()}, "
                    f"opted_out={lead.finance_opt_out})"
                )
            snippet = " ".join((message.content or "").split())[:180]
            self.stdout.write(f"    {created} | {snippet}")

        if options["apply"]:
            from linkedin.optout import mark_finance_optout

            applied = 0
            for lead, message, _created in matches:
                if mark_finance_optout(
                    lead,
                    reason="Backfill: explicit finance opt-out",
                    evidence=message.content or "",
                    source="backfill",
                ):
                    applied += 1
            self.stdout.write(self.style.SUCCESS(
                f"Applied {applied} new opt-out(s) across {len(seen)} lead(s)."
            ))

    def _scan(self):
        from django.contrib.contenttypes.models import ContentType

        from chat.models import ChatMessage
        from crm.models import Lead

        ct = ContentType.objects.get_for_model(Lead)
        leads = {lead.pk: lead for lead in Lead.objects.all()}
        results = []
        messages = (
            ChatMessage.objects.filter(content_type=ct, is_outgoing=False)
            .order_by("creation_date")
        )
        for message in messages.iterator():
            if not is_finance_optout(message.content or ""):
                continue
            lead = leads.get(message.object_id)
            if lead is not None:
                results.append((lead, message, message.creation_date))
        return results
